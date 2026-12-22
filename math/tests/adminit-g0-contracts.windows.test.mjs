import test from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
const path=new URL('../scripts/adminit-containment/collect-g0.ps1',import.meta.url);
for(const shell of ['powershell.exe','pwsh.exe'])test('G0 parse only: '+shell,{skip:process.platform!=='win32'?'Windows parser unavailable; NOT G0 execution':false},()=>{const command="$tokens=$null;$errors=$null;[void][System.Management.Automation.Language.Parser]::ParseFile($env:MATH_G0_PARSE_ONLY,[ref]$tokens,[ref]$errors);if($errors.Count){exit 1};'G0_PARSE_PASS'";const out=execFileSync(shell,['-NoLogo','-NoProfile','-NonInteractive','-Command',command],{env:{...process.env,MATH_G0_PARSE_ONLY:decodeURIComponent(path.pathname).replace(/^\//,'')},windowsHide:true,timeout:15000,encoding:'utf8'});assert.equal(out.trim(),'G0_PARSE_PASS');});
