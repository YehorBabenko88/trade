"""Local Chromium DOM regression with deferred API fixtures (not installed E2E).

Run: CHROME_PATH=/usr/bin/chromium python tests/browser/monitor_races.py
Set TERMINAN_SOURCE_ROOT for an exact source-fragment inverse overlay.
Requires Python playwright and an installed Chromium.
"""
import os
from pathlib import Path
import unittest
from playwright.sync_api import sync_playwright

ROOT = Path(os.environ.get('TERMINAN_SOURCE_ROOT', Path(__file__).resolve().parents[2]))
HTML = (ROOT / 'terminan/monitor.html').read_text(encoding='utf-8')
START = 'let jobsEpoch=' if 'let jobsEpoch=' in HTML else 'async function showResult(id)'
SOURCE = HTML[HTML.index(START):HTML.index('async function refreshSystem(){')]
HARNESS = '''
const e=id=>document.getElementById(id);
function td(row,text){const cell=document.createElement('td');cell.textContent=text==null?'—':String(text);row.append(cell);return cell}
function stateText(view){return view.state==='NOT_CONFIGURED'?'Grid не настроен':'Источник недоступен'}
const requests=[];const cancellations=[];
function getJSON(path){return new Promise((resolve,reject)=>requests.push({path,resolve,reject}))}
function ctlButton(cell,label,handler){const b=document.createElement('button');b.textContent=label;b.onclick=handler;cell.append(b)}
function cancelJob(id){cancellations.push(id)}
const job=(id,ready=true)=>({job_id:id,status:'COMPLETED',result_available:ready});
const list=(...rows)=>({state:'OK',data:rows});
const result=id=>({state:'OK',data:{job_id:id,status:'COMPLETED',metrics:{per_symbol:{BTCUSDT:{variants:{BASE:{profit:'0.1234567890123456789'}}}}}}});
'''


class MonitorRaces(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(executable_path=os.environ.get('CHROME_PATH', '/usr/bin/chromium'), args=['--no-sandbox'])

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.set_content('<table><tbody id="jobs"></tbody></table><p id="jobsmsg"></p><div id="result">Выберите задачу</div>')
        self.page.add_script_tag(content=HARNESS + SOURCE)

    def tearDown(self):
        self.page.close()

    def scenario(self, script):
        return self.page.evaluate('(async()=>{' + script + '})()')

    def test_old_success_cannot_restore_rows_after_new_failure(self):
        self.assertEqual(self.scenario("const a=refreshJobs(),b=refreshJobs();requests[1].reject(Error('new'));await b;requests[0].resolve(list(job('OLD')));await a;return e('jobs').rows.length"), 0)

    def test_old_failure_cannot_clear_new_rows(self):
        self.assertIn('NEW', self.scenario("const a=refreshJobs(),b=refreshJobs();requests[1].resolve(list(job('NEW')));await b;requests[0].reject(Error('old'));await a;return e('jobs').textContent"))

    def test_older_result_cannot_overwrite_new_selection(self):
        self.assertIn('NEW', self.scenario("const a=showResult('OLD'),b=showResult('NEW');requests[1].resolve(result('NEW'));await b;requests[0].resolve(result('OLD'));await a;return e('result').textContent"))

    def test_old_result_error_cannot_overwrite_new_selection(self):
        self.assertIn('NEW', self.scenario("const a=showResult('OLD'),b=showResult('NEW');requests[1].resolve(result('NEW'));await b;requests[0].reject(Error('old'));await a;return e('result').textContent"))

    def test_refresh_invalidates_unready_selection_and_late_result(self):
        self.assertEqual(self.scenario("const a=showResult('OLD'),b=refreshJobs();requests[1].resolve(list(job('OLD',false)));await b;requests[0].resolve(result('OLD'));await a;return e('result').textContent"), 'Результат больше не доступен')

    def test_refresh_pending_removes_rows_and_refuses_old_handler(self):
        self.assertEqual(self.scenario("const a=refreshJobs();requests[0].resolve(list(job('OLD')));await a;const button=e('jobs').querySelector('button');const cancel=e('jobs').querySelectorAll('button')[1];const b=refreshJobs();button.click();cancel.click();const pending=[e('jobs').rows.length,requests.length,cancellations.length];requests[1].resolve(list());await b;return pending"), [0,2,0])

    def test_wrong_result_identity_refused(self):
        self.assertIn('Несовпадение идентификатора задачи', self.scenario("const a=showResult('EXPECTED');requests[0].resolve(result('OTHER'));await a;return e('result').textContent"))

    def test_ready_control_and_nested_metric_preserved(self):
        self.assertEqual(self.scenario("const a=refreshJobs();requests[0].resolve(list(job('READY'),job('PENDING',false),job('UNKNOWN',null),{job_id:'MISSING'}));await a;const buttons=[...e('jobs').rows].map(r=>r.querySelector('button'));const flags=buttons.map(b=>b.disabled);buttons.forEach(b=>b.click());requests[1].resolve(result('READY'));await Promise.resolve();await Promise.resolve();return [flags,requests.length,e('result').textContent.includes('0.1234567890123456789'),e('result').textContent.includes('Equity: недоступно')]"), [[False,True,True,True],2,True,True])


if __name__ == '__main__':
    unittest.main(verbosity=2)
