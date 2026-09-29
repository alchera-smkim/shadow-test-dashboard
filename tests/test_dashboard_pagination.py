"""Exercise the generated dashboard JavaScript without a browser or API calls."""
import json
import re
import shutil
import subprocess
import unittest

from shadow_app.dashboard.generator import COLUMNS, records_from_rows, render


@unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JS tests")
class DashboardPaginationTest(unittest.TestCase):
    def test_navigation_filters_and_empty_results(self):
        rows = [
            {
                **dict.fromkeys(COLUMNS, ""),
                "id": i,
                "transaction_id": f"tx-{i:04d}",
                "attempt_id": f"attempt-{i:04d}",
                "s3_image_url": f"shadow/test-{i}.jpg",
                "customer_id": "314" if i % 2 else "332",
                "created_at": "2026-09-14 10:00:00",
                "ekyc_result": '{"success":true,"data":{}}',
                "shadow_result": '{"success":true,"data":{}}',
            }
            for i in range(1, 725)
        ]
        rows[0]["ekyc_result"] = json.dumps({"success": True, "data": {"userName": "SAMPLE NAME", "idType": "3"}})
        rows[0]["shadow_result"] = json.dumps({
            "result": {"code": "G0001", "message": "Success"},
            "content": {"user_name": "", "user_name_eng": "SAMPLE NAME", "id_type": "4"},
        })
        html = render(records_from_rows(rows))
        self.assertNotIn('value="no_result"', html)
        self.assertIn('id="casePageSize"', html)
        script = re.findall(r"<script>(.*?)</script>", html, re.S)[-1]
        harness = r"""
const assert = require('node:assert/strict');
const elements = new Map();
const defaults = {caseSort:'desc',casePageSize:'50',outcomeFilter:'all',ocrFieldFilter:'none',ssaFilter:'none'};
const document = {
  documentElement:{dataset:{theme:'light'}},
  querySelectorAll:()=>[],
  getElementById(id){
    if(!elements.has(id)) elements.set(id, {
      value:defaults[id]||'',style:{},dataset:{},handlers:{},
      addEventListener(event,fn){this.handlers[event]=fn},
      setCustomValidity(){},reportValidity(){},showModal(){},close(){},
      setAttribute(key,value){this[key]=value}
    });
    return elements.get(id);
  }
};
const localStorage={getItem:()=>null,setItem(){}};
const fetch=async()=>{throw new Error('No network in tests')};
const setInterval=()=>0;
"""
        assertions = r"""
const ids=()=>[...$('cases').innerHTML.matchAll(/data-detail="([^"]+)"/g)].map(m=>m[1]);
const click=id=>$(id).handlers.click();
const change=(id,value)=>{$(id).value=value;$(id).handlers.change({target:$(id)})};
assert.equal(casePageCount,15);
assert.equal(ids().length,50);
assert.equal(ids()[0],'724');
assert.equal($('casePrev').disabled,true);
const seen=[];
for(let page=1;page<=15;page++){
  seen.push(...ids());
  if(page<15)click('caseNext');
}
assert.equal(seen.length,724);
assert.equal(new Set(seen).size,724);
assert.equal(ids().length,24);
assert.equal(ids().at(-1),'1');
assert.equal($('caseNext').disabled,true);
assert.equal($('caseLast').disabled,true);
click('casePrev');assert.equal(casePage,14);
click('caseFirst');assert.equal(casePage,1);
click('caseLast');assert.equal(casePage,15);
change('casePageSize','100');
assert.equal(casePage,1);assert.equal(casePageCount,8);assert.equal(ids().length,100);
click('caseLast');
change('caseSort','asc');
assert.equal(casePage,1);assert.equal(ids()[0],'1');
click('caseLast');
change('customer','314');
assert.equal(casePage,1);assert.equal(casePageCount,4);
assert.ok(ids().every(id=>Number(id)%2===1));
click('caseLast');assert.equal(ids().length,62);
change('dateFrom','2026-09-14');assert.equal(casePage,1);
change('ocrFieldFilter','any');
assert.equal(ids().length,0);
assert.equal($('caseRange').textContent,'전체 0건');
assert.equal($('casePageInfo').textContent,'0 / 0 페이지');
for(const id of ['caseFirst','casePrev','caseNext','caseLast'])assert.equal($(id).disabled,true);
change('ocrFieldFilter','none');
change('casePageSize','200');
assert.equal(ids().length,200);assert.equal(casePageCount,2);
casePage=99;renderCases(filtered());assert.equal(casePage,2);
const search=value=>{$('caseIdSearch').value=value;$('caseIdSearch').handlers.input()};
search('  TX-0001  ');
assert.equal(casePage,1);assert.deepEqual(ids(),['1']);
search('attempt-0723');assert.deepEqual(ids(),['723']);
search('tx-0002');assert.equal(ids().length,0); // Customer filter remains active.
change('customer','');assert.deepEqual(ids(),['2']);
search('tx-00');assert.equal(ids().length,99);
search('<nonexistent>');assert.equal(ids().length,0);
search('');assert.equal(ids().length,200);assert.equal(casePageCount,4);
// Every REAL/FAKE/missing combination: missing is not an opposite verdict.
for(const filter of ['shadow_real','ekyc_real','both_fake']){
  change('ssaFilter',filter);
  assert.equal(casePage,1);
  for(const ekyc of [true,false,null])for(const shadow of [true,false,null]){
    const row={...DATA[0],ssaEkyc:ekyc,ssaShadow:shadow};
    const expected=filter==='shadow_real'?(ekyc===false&&shadow===true):
      filter==='ekyc_real'?(ekyc===true&&shadow===false):(ekyc===false&&shadow===false);
    assert.equal(caseMatches(row),expected,`${filter}: ${ekyc}/${shadow}`);
  }
}
"""
        assertions += r"""
change('ssaFilter','unavailable');
const failed={...DATA[0],ssaEkyc:null,ssaShadow:true,ssaBackfill:{quram:{status:'failed',http:400,code:'O003',message:'<script>bad</script>'}}};
assert.equal(caseMatches(failed),true);
assert.equal(caseMatches({...failed,ssaEkyc:false}),false);
assert.equal(caseMatches({...failed,ssaBackfill:{}}),false);
const success={...DATA[0],ekycState:'success',ekycMessage:'OCR processed successfully',ssaBackfill:{}};
assert.ok(requestErrorDetail(success,'quram','ocr').includes('OCR processed successfully'));
assert.equal(requestErrorDetail(success,'quram','ssa'),'');
assert.equal(requestErrorDetail({...success,ekycMessage:''},'quram','ocr'),'');
assert.ok(requestErrorDetail({...success,ekycMessage:'<script>test</script>'},'quram','ocr').includes('&lt;script&gt;'));
assert.ok(requestErrorDetail({...success,ssaBackfill:{quram:{status:'succeeded',message:'SSA response message'}}},'quram','ssa').includes('SSA response message'));
const detail=ssaBackfillDetail(failed);
assert.equal(requestErrorDetail(failed,'quram','ocr'),'');
assert.ok(requestErrorDetail(failed,'quram','ssa').includes('O003'));
const integrated={...failed,operation:'OCR_SSA',ekycState:'failure',ekycError:'O003',ekycMessage:'Invalid ID',ssaBackfill:{}};
assert.equal(ssaUnavailable(integrated,'quram'),true);
assert.equal(requestErrors(integrated,'quram')[0].title,'OCR·SSA 요청 실패');
const same={...integrated,ssaBackfill:{quram:{status:'failed',code:'O003',message:'Invalid ID'}}};
assert.equal(requestErrors(same,'quram').length,2);
assert.equal(requestErrors(same,'quram')[0].title,'OCR 요청 실패');
assert.ok(requestErrorDetail(same,'quram','ssa').includes('O003'));
assert.ok(requestErrorDetail(same,'quram','ocr').includes('O003'));
assert.equal(requestErrorDetail(integrated,'quram','ssa'),'');
assert.ok(requestErrorDetail(integrated,'quram','ocr').includes('OCR·SSA 요청 실패'));
const different={...same,ssaBackfill:{quram:{status:'failed',code:'O008',message:'Engine error'}}};
assert.ok(requestErrorDetail(different,'quram','ocr').includes('O003'));
assert.ok(!requestErrorDetail(different,'quram','ocr').includes('O008'));
assert.ok(requestErrorDetail(different,'quram','ssa').includes('O008'));
assert.ok(!requestErrorDetail(different,'quram','ssa').includes('O003'));
assert.equal(requestErrors({...same,ssaBackfill:{quram:{status:'failed',code:'O008',message:'Engine error'}}},'quram').length,2);
assert.equal(requestErrors({...same,ekycState:'success'},'quram').length,1);
assert.equal(ssaUnavailable({...same,ssaEkyc:true},'quram'),false);
assert.equal(ssaUnavailable({...integrated,operation:'미상'},'quram'),false);
change('ssaFilter','none');
change('caseSort','desc');
change('caseSort','asc');
assert.equal($('caseSort').value,'asc');
change('caseSort','desc');
assert.equal($('caseSort').value,'desc');
assert.ok(detail.includes('판정 불가'));
assert.ok(detail.includes('O003'));
for(const removed of ['SSA 요청 실패','SSA 요청 성공','오류 상세','마지막 시도']){
  assert.ok(!detail.includes(removed),removed);
}
assert.ok(detail.includes('&lt;script&gt;'));
assert.ok(!detail.includes('<script>bad'));
const replacement=characterDiff('ABC','AXC');
assert.equal(replacement.ekyc,'A<mark class="diff-token diff-ekyc">B</mark>C');
assert.equal(replacement.shadow,'A<mark class="diff-token diff-shadow">X</mark>C');
const insertion=characterDiff('ABCD','ABXCD');
assert.equal(insertion.ekyc,'ABCD');
assert.equal(insertion.shadow,'AB<mark class="diff-token diff-shadow">X</mark>CD');
const missing=characterDiff('', '<script>');
assert.ok(missing.ekyc.includes('값 없음'));
assert.ok(missing.shadow.includes('&lt;script&gt;'));
assert.ok(!missing.shadow.includes('<script>'));
const unicode=characterDiff('홍길동','홍길순');
assert.ok(unicode.ekyc.includes('diff-ekyc">동</mark>'));
assert.ok(unicode.shadow.includes('diff-shadow">순</mark>'));
const detailRow=JSON.parse(JSON.stringify(DATA[0]));
detailRow.id='diff-detail';
detailRow.mismatches=['user_name'];
detailRow.fields.user_name={comparable:true,matched:false,mismatched:true};
detailRow.values.user_name={ekyc:'ABC',shadow:'AXC'};
DATA.push(detailRow);
openDetail('diff-detail');
assert.ok($('detailBody').innerHTML.includes('문자 차이 범례'));
assert.ok($('detailBody').innerHTML.includes('diff-ekyc">B</mark>'));
assert.ok($('detailBody').innerHTML.includes('diff-shadow">X</mark>'));
openDetail('1');
assert.equal(($('detailBody').innerHTML.match(/SAMPLE NAME/g)||[]).length,2);
assert.ok(!$('detailBody').innerHTML.includes('문자 차이 범례'));
assert.ok($('detailBody').innerHTML.includes('<td>ID type</td><td class="raw">3</td><td class="raw">4</td><td>—</td>'));
assert.ok(!$('cases').innerHTML.includes('ID type'));
assert.ok(!$('fields').innerHTML.includes('ID type'));
openDetail('2');
assert.ok($('detailBody').innerHTML.includes('<td>ID type</td><td class="raw">—</td><td class="raw">—</td><td>—</td>'));
change('ocrFieldFilter','user_name');
assert.ok(!ids().includes('1'));
"""
        result = subprocess.run(
            [shutil.which("node"), "-"],
            input=harness + script + assertions,
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
