import assert from 'node:assert/strict';
import {mkdtempSync,writeFileSync,readFileSync,mkdirSync,rmSync,lstatSync,realpathSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join,resolve,dirname} from 'node:path';
import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
const sha=b=>createHash('sha256').update(b).digest('hex');
const git=process.env.PREFLIGHT_TEST_GIT??(process.platform==='win32'?'C:/Program Files/Git/cmd/git.exe':'/usr/bin/git');
function fixture(base=tmpdir()){const root=realpathSync.native(mkdtempSync(join(base,'g0-source-')));const g=(...args)=>execFileSync(git,['--no-replace-objects',...args],{cwd:root,encoding:'utf8',stdio:['ignore','pipe','pipe']}).trim();g('init','-q');g('config','core.autocrlf','false');g('config','user.email','synthetic@example.invalid');g('config','user.name','Synthetic');g('remote','add','origin','https://github.com/YehorBabenko88/math.git');mkdirSync(join(root,'src'));writeFileSync(join(root,'src/a.txt'),'synthetic\n');g('add','.');g('commit','-qm','synthetic');const head=g('rev-parse','HEAD'),tree=g('rev-parse','HEAD^{tree}');g('checkout','--detach',head);const oid=g('rev-parse','HEAD:src/a.txt');const pins={head,tree,blobs:[{path:'src/a.txt',mode:'100644',oid,sha256:sha(readFileSync(join(root,'src/a.txt')))}]};return{root,g,pins,dispose:()=>{assert.equal(dirname(resolve(root)).toLowerCase(),realpathSync.native(base).toLowerCase());assert.ok(root.includes('g0-source-'));assert.equal(lstatSync(root).isSymbolicLink(),false);rmSync(root,{recursive:true,force:true});}};}
export {fixture,git,sha};
