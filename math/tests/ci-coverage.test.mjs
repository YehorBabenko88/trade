import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile,mkdtemp,writeFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';


// Exact A36 synthetic exception, not a general exemption from qualification.
const excluded = "github.head_ref != 'fix/walk-forward-forecast-guard' && github.ref != 'refs/heads/fix/walk-forward-forecast-guard'";
const matrixGuard = '    if: ${{ '+excluded+' }}';
const aggregateGuard = '    if: ${{ (always()) && '+excluded+' }}';
function assertAggregateContract(sql){
 sql=sql.replace(/\r\n/g,'\n'); // YAML semantics are independent of checkout line endings.
 const matrix = sql.split('  postgres-integration:\n')[1]?.split('  windows-native:\n')[0];
 const windows = sql.split('  windows-native:\n')[1]?.split('  full-ci-coverage:\n')[0];
 const aggregate = sql.split('  full-ci-coverage:\n')[1];
 assert.ok(matrix && windows && aggregate, 'both suites and their aggregate gate must exist');
 assert.deepEqual(matrix.split('\n').filter(line=>/^    if:/.test(line)),[matrixGuard]);
 assert.deepEqual(windows.split('\n').filter(line=>/^    if:/.test(line)),[matrixGuard]);
 assert.deepEqual(aggregate.split('\n').filter(line=>/^    if:/.test(line)),[aggregateGuard]);
 assert.match(matrix,/^        node: \['22', '24'\]$/m);
 assert.match(matrix,/^        postgres: \['16', '18'\]$/m);
 assert.match(matrix,/^        run: node scripts\/test-full-ci\.mjs portable$/m);
 assert.match(windows,/^        node: \['22', '24'\]$/m);
 assert.match(windows,/^    runs-on: windows-2022$/m);
 assert.match(windows,/^        run: node scripts\/test-full-ci\.mjs windows$/m);
 assert.match(aggregate,/^    needs: \[postgres-integration, windows-native\]$/m);
 assert.match(aggregate,/^          POSTGRES_RESULT: \$\{\{ needs\.postgres-integration\.result \}\}$/m);
 assert.match(aggregate,/^          WINDOWS_RESULT: \$\{\{ needs\.windows-native\.result \}\}$/m);
 assert.match(aggregate,/^        run: test "\$POSTGRES_RESULT" = success && test "\$WINDOWS_RESULT" = success$/m);
 assert.doesNotMatch(aggregate,/continue-on-error|\|\|\s*true/);
}
test('aggregate contract rejects broadened synthetic exclusion, missing always, weakened result and missing matrix cell',async()=>{
 const sql=await readFile(new URL('../../.github/workflows/math-postgres-integration.yml',import.meta.url),'utf8');
 assertAggregateContract(sql);
 assertAggregateContract(sql.replace(/\r?\n/g,'\r\n'));
 for(const mutated of [
  sql.replace(aggregateGuard,aggregateGuard.replace(' && ',' || ')),
  sql.replace(aggregateGuard,matrixGuard),
  sql.replace(' && test "$WINDOWS_RESULT" = success',''),
  sql.replace('needs: [postgres-integration, windows-native]','needs: [postgres-integration]'),
  sql.replace('run: node scripts/test-full-ci.mjs windows','run: true'),
  sql.replace("node: ['22', '24']","node: ['22']"),
  sql.replace(matrixGuard,matrixGuard.replace('fix/walk-forward-forecast-guard','review/r41-math-absorption')),
 ]) {assert.notEqual(mutated,sql);assert.throws(()=>assertAggregateContract(mutated));}
});

test('mandatory PostgreSQL CI covers the full matrix without selective triggers or file filters',async()=>{
 const sql=await readFile(new URL('../../.github/workflows/math-postgres-integration.yml',import.meta.url),'utf8');
 assert.match(sql,/node: \['22', '24'\]/);assert.match(sql,/postgres: \['16', '18'\]/);
 assert.doesNotMatch(sql,/\b(?:paths|branches):|test-(?:skip|name)-pattern|\*-live\.test|continue-on-error/);
 assert.match(sql,/node scripts\/test-full-ci\.mjs/);assert.match(sql,/BOOK_INGESTION_PYTHON: python/);
 assert.match(sql,/persist-credentials: false/);assert.match(sql,/fail-fast: false/);
 assert.match(sql,/Full CI coverage/);assertAggregateContract(sql);
});
test('PDF and browser remain unconditional, bounded, read-only checks without test retries',async()=>{
 for(const file of ['book-ingestion.yml','browser.yml','ci.yml']){
  const sql=await readFile(new URL('../../.github/workflows/math-'+file,import.meta.url),'utf8');
  assert.doesNotMatch(sql,/\b(?:paths|branches):|pull_request_target|secrets\.|write-all|continue-on-error/);
  assert.match(sql,/timeout-minutes:/);assert.match(sql,/contents: read/);assert.match(sql,/persist-credentials: false/);
 }
 const browser=await readFile(new URL('../playwright.config.mjs',import.meta.url),'utf8');assert.match(browser,/retries:\s*0/);
});
test('strict runner rejects skipped, todo, failed and empty child suites, accepts complete suites',async()=>{
 const {runStrictTests}=await import('../scripts/test-full-ci.mjs');
 const directory=await mkdtemp(join(tmpdir(),'math-ci-contract-'));
 try{
  for(const [name,body,ok] of [
   ['pass',"test('works',()=>{});",true],
   ['skip',"test('missing',{skip:true},()=>{});",false],
   ['todo',"test('pending',{todo:true},()=>{});",false],
   ['fail',"test('broken',()=>{throw Error('regression')});",false],
   ['empty','',false],
  ]){
   const path=join(directory,name+'.test.mjs');await writeFile(path,"import test from 'node:test';\n"+body);
   const result=await runStrictTests({files:[path],quiet:true});assert.equal(result.ok,ok,name);
   assert.equal(result.summary!==null,true,name+' has final TAP summary');
   if(name==='pass'){
    assert.equal((await runStrictTests({files:[path],quiet:true,expectedTests:1})).ok,true);
    assert.equal((await runStrictTests({files:[path],quiet:true,expectedTests:2})).ok,false);
   }
  }
 }finally{await rm(directory,{recursive:true,force:true});}
});
test('OS inventory assigns every test file to exactly one hosted suite',async()=>{
 const {ciInventory}=await import('../scripts/test-full-ci.mjs');
 const inventory=ciInventory(['native.windows.test.mjs','browser.test.mjs','fixtures.mjs','db-live.test.mjs']);
 assert.deepEqual(inventory,{
  files:['browser.test.mjs','db-live.test.mjs','native.windows.test.mjs'],
  portable:['browser.test.mjs','db-live.test.mjs'],
  windows:['native.windows.test.mjs'],
 });
 assert.throws(()=>ciInventory(['db-live.test.mjs']),/Both OS suites/);
});
test('full CI refuses missing dependencies, inherited test selectors and non-test database targets',async()=>{
 const {runStrictTests,validateFullCiEnvironment}=await import('../scripts/test-full-ci.mjs');
 const env={BOOK_INGESTION_PYTHON:'python',MATH_UNIVERSE_TEST_DATABASE_URL:'postgres://math_test@127.0.0.1/math_universe_test'};
 assert.doesNotThrow(()=>validateFullCiEnvironment(env));
 for(const invalid of [{...env,BOOK_INGESTION_PYTHON:''},{...env,MATH_UNIVERSE_TEST_DATABASE_URL:''},{...env,MATH_UNIVERSE_TEST_DATABASE_URL:'postgres://operator@db.example/production'}])assert.throws(()=>validateFullCiEnvironment(invalid));
 for(const selector of ['--test-skip-pattern=x','--test-name-pattern=x','--test-only'])await assert.rejects(runStrictTests({files:['unused.test.mjs'],env:{NODE_OPTIONS:selector},quiet:true}),/filters/);
 await assert.rejects(runStrictTests({files:[]}),/inventory/);
});
