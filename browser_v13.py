"""Offline DOM + real API bridge; no external network; test data not study annotations."""
import os,sys,tempfile,pathlib,json
ROOT=pathlib.Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
import app as a
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright
from training import LESSONS,PRACTICE
from academy import WORKED_CHECKS
with tempfile.TemporaryDirectory() as tmp:
 a.DB=pathlib.Path(tmp)/'db.sqlite3';a.init();creds=json.loads((pathlib.Path(tmp)/'initial_credentials.json').read_text());errors=[]
 with sync_playwright() as p:
  browser=p.chromium.launch(executable_path=os.getenv('CHROMIUM_PATH','/usr/bin/chromium'),headless=True,args=['--no-sandbox']);client=TestClient(a.app);page=browser.new_page(viewport={'width':1440,'height':1000});page.on('pageerror',lambda e:errors.append(str(e)));page.on('dialog',lambda d:d.accept())
  def fetch(path,opt):
   response=client.request(opt.get('method','GET'),path,headers=opt.get('headers',{}),content=opt.get('body'))
   try:data=response.json()
   except Exception:data={'detail':response.text}
   return {'ok':response.is_success,'status':response.status_code,'data':data}
  page.expose_function('qaFetch',fetch);page.set_content('<html><body><div id="app"></div><div id="toast"></div></body></html>');page.add_style_tag(content=(ROOT/'static/style.css').read_text());page.evaluate('''() => {window.fetch=async(path,opt={})=>{const r=await window.qaFetch(path,opt);return {ok:r.ok,status:r.status,json:async()=>r.data}}}''');
  for name in ['i18n.js','annotation_bn.js','app.js']:page.add_script_tag(content=(ROOT/'static'/name).read_text())
  page.locator('#username').fill('A1');page.locator('#password').fill(creds['A1']);page.locator('#login-form button').click();page.locator('#old').fill(creds['A1']);page.locator('#new').fill('secure-password-for-browser-qa');page.locator('#confirm').fill('secure-password-for-browser-qa');page.locator('#change-form button').click()
  page.locator('#practice-queue').wait_for();assert page.locator('#practice-queue').is_disabled()
  page.locator('#ui-language').select_option('bn');page.wait_for_function("document.documentElement.dataset.language==='bn'")
  page.screenshot(path='/mnt/data/NDS_v1.3_Validation96_Training.png')
  assert page.get_by_text('আমরা কী মাপছি?',exact=True).is_visible()
  for i,(lid,*_) in enumerate(LESSONS):
   b=page.locator(f'[data-course-answer="{lid}:{PRACTICE[i]["answer"]}"]');b.wait_for();b.click();page.wait_for_function(f"document.querySelector('[data-course-answer=\"{lid}:{PRACTICE[i]['answer']}\"]')?.disabled")
  page.locator('.academy-worked').first.wait_for();assert page.locator('#practice-queue').is_disabled();page.locator('#ui-language').select_option('en');page.locator('.academy-worked').first.scroll_into_view_if_needed();page.screenshot(path='/mnt/data/NDS_v1.3_Validation96_Worked.png')
  for lid,q in WORKED_CHECKS.items():
   page.locator(f'[data-course-answer="{lid}:{q["answer"]}"]').click();page.wait_for_function(f"document.querySelector('[data-course-answer=\"{lid}:{q['answer']}\"]')?.disabled")
  assert page.locator('#practice-queue').is_enabled();page.locator('#practice-queue').click();page.locator('[data-pair="REAL-P01"]').click();page.locator('#holistic-form').wait_for();assert page.locator('[data-dim]').count()==0
  page.locator('#ui-language').select_option('bn');page.wait_for_function("document.documentElement.dataset.language==='bn'");page.locator('#holistic-form').scroll_into_view_if_needed();page.screenshot(path='/mnt/data/NDS_v1.3_Validation96_Holistic.png');page.locator('#holistic-score').fill('30');page.locator('#holistic-reason').fill('The articles share the launch event but their emphasis differs.');page.locator('#holistic-form button').click();page.locator('[data-dim="D1"]').wait_for();page.locator('#new-record').click()
  page.locator('[data-field-key="eligible"]').wait_for();assert page.get_by_text('এটি কি সত্যিই গল্পের একটি বিষয়?',exact=True).is_visible();assert page.locator('[data-field-key="eligible"] option').all_text_contents()[1]=='Yes';page.locator('#ui-language').select_option('en');assert page.get_by_text('Is this really a topic in the story?',exact=True).is_visible()
  assert not errors,errors;print('Browser/API bilingual and gating smoke: PASS');client.close();browser.close()
