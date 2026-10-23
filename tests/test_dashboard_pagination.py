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
                "created_at": "2026-09-14 10:00:00", "requested_operations": "OCR_SSA",
                "request_path": "/api/ocr/passport-overseas",
                "ekyc_result": '{"success":true,"data":{}}',
                "shadow_result": '{"success":true,"data":{}}',
            }
            for i in range(1, 725)
        ]
        common_fields = {
            "mrz1": "SAMPLE MRZ ONE", "mrz2": "SAMPLE MRZ TWO", "gender": "M",
            "birth_date": "19900101", "expiry_date": "20300101",
            "passport_no": "SAMPLE123", "nationality": "KOR",
        }
        rows[0]["ekyc_result"] = json.dumps({
            "success": True, "data": {**common_fields, "userName": "SAMPLE NAME", "idType": "3"},
        })
        rows[0]["shadow_result"] = json.dumps({
            "result": {"code": "G0001", "message": "Success"},
            "content": {**common_fields, "user_name": "", "user_name_eng": "SAMPLE NAME", "id_type": "4"},
        })
        rows[1]["ekyc_result"] = rows[0]["ekyc_result"]
        rows[1]["shadow_result"] = json.dumps({
            "success": True, "data": {**common_fields, "user_name": "SAMPLE NAME", "id_type": 3},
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
assert.deepEqual(ids(),['1']);
assert.ok($('cases').innerHTML.includes('<span class="pill">ID type</span>'));
change('ocrFieldFilter','id_type');
assert.deepEqual(ids(),['1']);
change('ocrFieldFilter','user_name');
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
    const expected=filter==='shadow_real'?(shadow===true&&ekyc!==true):
      filter==='ekyc_real'?(ekyc===true&&shadow!==true):(ekyc===false&&shadow===false);
    assert.equal(caseMatches(row),expected,`${filter}: ${ekyc}/${shadow}`);
  }
}
"""
        assertions += r"""
change('ssaFilter','mismatch');
for(const ekyc of [true,false,null])for(const shadow of [true,false,null]){
 const row={...DATA[0],ekycState:'success',shadowState:'success',ssaEkyc:ekyc,ssaShadow:shadow,ssaBackfill:{}};
 assert.equal(caseMatches(row),ekyc!==shadow,`mismatch: ${ekyc}/${shadow}`);
}
const failedVerdict={...DATA[0],ekycState:'failure',shadowState:'success',ssaEkyc:true,ssaShadow:true,ssaBackfill:{}};
assert.equal(caseMatches(failedVerdict),false); // stored verdict wins over original OCR failure
assert.equal(caseMatches({...failedVerdict,shadowState:'failure'}),false);
const failed={...DATA[0],ssaEkyc:null,ssaShadow:true,ssaBackfill:{quram:{status:'failed',code:'O003',message:'history only'}}};
assert.equal(caseMatches(failed),true);
assert.ok(ssaProviderChip(failed,'quram').includes('판정 불가'));
const success={...DATA[0],ekycState:'success',ekycMessage:'OCR processed successfully'};
assert.ok(requestErrorDetail(success,'quram','ocr').includes('OCR processed successfully'));
assert.equal(requestErrorDetail(success,'quram','ssa'),'');
assert.equal(requestErrorDetail({...success,ssaBackfill:{quram:{status:'succeeded',message:'history only'}}},'quram','ssa'),'');
const detail=ssaBackfillDetail(failed);
assert.ok(!detail.includes('history only'));
const integrated={...failed,operation:'OCR_SSA',ekycState:'failure',ekycError:'O003',ekycMessage:'Invalid ID'};
assert.ok(requestErrorDetail(integrated,'quram','ocr').includes('O003'));
assert.ok(requestErrorDetail(integrated,'quram','ocr').includes('Invalid ID'));
assert.equal(requestErrorDetail(integrated,'quram','ssa'),'');
assert.equal(ssaUnavailable({...integrated,ssaEkyc:true},'quram'),false);
assert.ok(ssaProviderChip({...integrated,ssaEkyc:true},'quram').includes('REAL'));
assert.ok(ssaProviderChip({...integrated,operation:'OCR',ssaEkyc:false},'quram').includes('FAKE'));
const transport={...integrated,shadowState:'failure',shadowError:null,shadowMessage:null,failureDetails:[{stage:'SHADOW_PROVIDER',type:'WebClientRequestException'},{stage:'EKYC_PROVIDER',type:'OtherError'}]};
const shadowError=requestErrorDetail(transport,'shadow','ocr');
assert.ok(shadowError.includes('오류 코드 없음 · WebClientRequestException'));
assert.ok(!shadowError.includes('응답 메시지 없음'));
assert.ok(!shadowError.includes('SHADOW_PROVIDER'));
assert.ok(!shadowError.includes('OtherError'));
assert.ok(!requestErrorDetail(transport,'quram','ocr').includes('OtherError')); // response takes priority over collection history
assert.ok(requestErrorDetail({...transport,shadowError:502,shadowMessage:'Bad gateway'},'shadow','ocr').includes('502 · Bad gateway'));
assert.ok(requestErrorDetail({...transport,failureDetails:[{stage:'SHADOW_PROVIDER',type:'<script>bad</script>'}]},'shadow','ocr').includes('&lt;script&gt;'));
for(const http of [502,503]){
 const rawDetail=requestErrorDetail({...transport,shadowHttp:http,shadowRawBody:`error code: ${http}\n`,shadowError:http,shadowMessage:`error code: ${http}`,failureDetails:[{stage:'SHADOW_PROVIDER',type:'InvalidJsonResponse'}]},'shadow','ocr');
 assert.ok(rawDetail.includes(`error code: ${http}`));
 assert.ok(!rawDetail.includes('InvalidJsonResponse'));
 assert.ok(!rawDetail.includes(`${http} · error code`));
}
const problemDetail=requestErrorDetail({...transport,shadowHttp:404,shadowError:'C0001',shadowMessage:'Resource not found'},'shadow','ocr');
assert.ok(problemDetail.includes('C0001 · Resource not found'));
assert.ok(!problemDetail.includes('WebClientRequestException'));
assert.ok(!problemDetail.includes('HTTP 404'));
assert.ok(requestErrorDetail({...transport,shadowRawBody:'<script>bad</script>'},'shadow','ocr').includes('&lt;script&gt;'));
const transportDetail={...transport,id:'transport-detail'};DATA.push(transportDetail);openDetail('transport-detail');
assert.ok(!$('detailBody').innerHTML.includes('<h2>수집 오류</h2>'));
assert.ok($('detailBody').innerHTML.includes('오류 코드 없음 · WebClientRequestException'));
const ssaOnly={...integrated,operation:'SSA'};
assert.ok(requestErrorDetail(ssaOnly,'quram','ssa').includes('O003'));
change('ssaFilter','none');
change('caseSort','desc');
change('caseSort','asc');
assert.equal($('caseSort').value,'asc');
change('caseSort','desc');
assert.equal($('caseSort').value,'desc');
const replacement=characterDiff('ABC','AXC');
assert.equal(replacement.ekyc,'A<mark class="diff-token diff-ekyc">B</mark>C');
assert.equal(replacement.shadow,'A<mark class="diff-token diff-shadow">X</mark>C');
const insertion=characterDiff('ABCD','ABXCD');
assert.equal(insertion.ekyc,'ABCD');
assert.equal(insertion.shadow,'AB<mark class="diff-token diff-shadow">X</mark>CD');
const datePrefix=characterDiff('280627','20280627');
assert.equal(datePrefix.ekyc,'280627');
assert.equal(datePrefix.shadow,'<mark class="diff-token diff-shadow">20</mark>280627');
const reverseDatePrefix=characterDiff('20280627','280627');
assert.equal(reverseDatePrefix.ekyc,'<mark class="diff-token diff-ekyc">20</mark>280627');
assert.equal(reverseDatePrefix.shadow,'280627');
const contained=characterDiff('ABA','AABA!');
assert.equal(contained.ekyc,'ABA');
assert.equal(contained.shadow,'<mark class="diff-token diff-shadow">A</mark>ABA<mark class="diff-token diff-shadow">!</mark>');
const escapedPrefix=characterDiff('홍길동','<홍길동');
assert.equal(escapedPrefix.shadow,'<mark class="diff-token diff-shadow">&lt;</mark>홍길동');
assert.deepEqual(characterDiff('동일','동일'),{ekyc:'동일',shadow:'동일'});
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
const dateRow=JSON.parse(JSON.stringify(DATA[0]));
dateRow.id='date-prefix-detail';
dateRow.mismatches=['expiry_date'];
dateRow.fields.expiry_date={comparable:true,matched:false,mismatched:true};
dateRow.values.expiry_date={ekyc:'280627',shadow:'20280627'};
DATA.push(dateRow);
openDetail('date-prefix-detail');
assert.ok($('detailBody').innerHTML.includes('<td>만료일</td><td class="raw">280627</td><td class="raw"><mark class="diff-token diff-shadow">20</mark>280627</td><td><span class="status bad">불일치</span></td>'));
openDetail('1');
assert.equal(($('detailBody').innerHTML.match(/SAMPLE NAME/g)||[]).length,2);
assert.ok($('detailBody').innerHTML.includes('문자 차이 범례'));
assert.ok($('detailBody').innerHTML.includes('<td>ID type</td><td class="raw"><mark class="diff-token diff-ekyc">3</mark></td><td class="raw"><mark class="diff-token diff-shadow">4</mark></td><td><span class="status bad">불일치</span></td>'));
assert.equal(($('detailBody').innerHTML.match(/<td>ID type<\/td>/g)||[]).length,1);
assert.ok($('fields').innerHTML.includes('<td>ID type</td><td class="center">2</td><td class="center">1</td>'));
assert.equal($('allMatch').textContent,'50.0%');
openDetail('2');
assert.ok(!$('detailBody').innerHTML.includes('문자 차이 범례'));
assert.ok($('detailBody').innerHTML.includes('<td>ID type</td><td class="raw">3</td><td class="raw">3</td><td><span class="status good">일치</span></td>'));
openDetail('3');
assert.ok($('detailBody').innerHTML.includes('<td>ID type</td><td class="raw">—</td><td class="raw">—</td><td><span class="status">비교 불가</span></td>'));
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
