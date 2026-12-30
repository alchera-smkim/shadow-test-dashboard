"""Compare server pagination and aggregation with the existing client-side behavior."""

import json
import re
import shutil
import subprocess
import unittest

from shadow_app.dashboard.generator import records_from_rows, render
from shadow_app.dashboard.preview_samples import sample_rows
from shadow_app.dashboard.query import DashboardQueries, StaleSnapshot


HARNESS = r"""
const elements=new Map();
const defaults={caseSort:'desc',casePageSize:'50',outcomeFilter:'all',ocrFieldFilter:'none',ssaFilter:'none'};
const document={
 documentElement:{dataset:{theme:'light'}},querySelectorAll:()=>[],
 getElementById(id){
  if(!elements.has(id))elements.set(id,{
   value:defaults[id]||'',style:{},handlers:{},dataset:{},open:false,
   addEventListener(event,fn){this.handlers[event]=fn},
   setCustomValidity(){},reportValidity(){},setAttribute(key,value){this[key]=value},
   showModal(){this.open=true},close(){this.open=false;if(this.handlers.close)this.handlers.close()}
  });
  return elements.get(id);
 }
};
const localStorage={getItem:()=>null,setItem(){}};
const setInterval=()=>0;
"""


def sample_records():
    base = records_from_rows(sample_rows())
    records = []
    for index in range(1, 281):
        day = f"2026-12-{17 + index % 2}"
        records.append({
            **base[(index - 1) % len(base)], "id": str(index),
            "created": f"{day} 03:00:00", "day": day,
            "transaction": f"TX-{index:04d}", "attempt": f"attempt-{index:04d}",
            "imageAvailable": index % 23 != 0,
        })
    records.append({**records[0], "id": "image-backfill:sample1", "resultSource": "image_backfill"})
    records.append({**records[0], "id": "image-backfill:sample10", "resultSource": "image_backfill"})
    records.append({**records[0], "id": "image-backfill:sample2", "resultSource": "image_backfill"})
    return records


def parameters(values):
    return {key: [str(value)] for key, value in values.items()}


@unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JS tests")
class DashboardServerQueryTest(unittest.TestCase):
    def setUp(self):
        self.records = sample_records()
        self.snapshot = DashboardQueries(iter(self.records))
        self.addCleanup(self.snapshot.close)

    def javascript(self, script, assertions, *, fetch=None):
        body = HARNESS + (fetch or "const fetch=async()=>{throw new Error('No network')};\n")
        result = subprocess.run(
            [shutil.which("node"), "-"], input=body + script + assertions,
            text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        return result.stdout

    def test_server_rows_and_statistics_match_static_filters(self):
        fixtures = [
            {}, {"page": 2}, {"page": 999}, {"size": 100, "page": 2},
            {"size": 200, "sort": "asc"}, {"customer": self.records[0]["customer"]},
            {"customer": "no-such-customer"}, {"document": "driver_license"},
            {"document": "alien_back"}, {"document": "passport_overseas"},
            {"from": "2026-12-18", "to": "2026-12-18"},
            {"document": "driver_license", "ocr": "any", "ssa": "mismatch"},
            {"document": "driver_license", "ocr": "driver_no", "sort": "asc"},
            {"document": "idcard", "customer": self.records[0]["customer"], "outcome": "shadow_only"},
            {"search": "  tx-0001  "}, {"search": "ATTEMPT-003"}, {"search": "not-found"},
            *[{"outcome": value} for value in ("shadow_only", "ekyc_only", "both_failure")],
            *[{"ssa": value} for value in ("mismatch", "unavailable", "ekyc_real", "shadow_real", "both_fake")],
            *[{"ocr": value} for value in ("any", "user_name", "id_type", "expiry_date", "permission_date")],
        ]
        script = re.findall(r"<script>(.*?)</script>", render(self.records), re.S)[-1]
        assertions = "\nconst fixtures=" + json.dumps(fixtures) + r""";
const results=fixtures.map(q=>{
 $('dateFrom').value=q.from??days[0];$('dateTo').value=q.to??days.at(-1);
 $('customer').value=q.customer??'';$('documentFilter').value=q.document??'';
 $('outcomeFilter').value=q.outcome??'all';$('ocrFieldFilter').value=q.ocr??'none';
 $('ssaFilter').value=q.ssa??'none';$('caseIdSearch').value=q.search??'';
 const rows=filtered(),dir=q.sort==='asc'?1:-1;
 const cases=rows.filter(caseMatches).sort((a,b)=>dir*(a.created.localeCompare(b.created)||String(a.id).localeCompare(String(b.id),undefined,{numeric:true})));
 const size=q.size??50;const pageCount=Math.max(1,Math.ceil(cases.length/size));const page=Math.min(q.page??1,pageCount);
 return {stats:collectStats(rows),ids:cases.slice((page-1)*size,page*size).map(r=>r.id),total:cases.length,page,page_count:pageCount};
});
console.log(JSON.stringify(results));
"""
        expected = json.loads(self.javascript(script, assertions))
        for fixture, baseline in zip(fixtures, expected):
            with self.subTest(fixture=fixture):
                actual = self.snapshot.query(parameters(fixture))
                self.assertEqual(baseline["stats"], actual["stats"])
                cases = actual["cases"]
                self.assertEqual(baseline["ids"], [row["id"] for row in cases["rows"]])
                for key in ("total", "page", "page_count"):
                    self.assertEqual(baseline[key], cases[key])
                self.assertTrue(all("values" not in row and "providerCalls" not in row
                                    and "transaction" not in row and "attempt" not in row
                                    for row in cases["rows"]))

    def test_detail_is_available_without_an_image_and_snapshot_guarded(self):
        result = self.snapshot.query({})
        row_id = result["cases"]["rows"][0]["id"]
        original = next(row for row in self.records if row["id"] == row_id)
        self.assertEqual(original, json.loads(self.snapshot.detail(row_id, result["generation"])))
        self.assertEqual(len(self.records), result["options"]["records"])
        self.assertFalse(json.loads(self.snapshot.detail("23"))["imageAvailable"])
        self.assertIsNone(self.snapshot.detail("does-not-exist"))
        with self.assertRaises(StaleSnapshot):
            self.snapshot.detail(row_id, "old-generation")

    def test_server_mode_browser_fetches_only_pages_and_clicked_detail(self):
        first = self.snapshot.query({})
        second = self.snapshot.query(parameters({"page": 2}))
        filtered = self.snapshot.query(parameters({"document": "driver_license"}))
        detail_id = filtered["cases"]["rows"][0]["id"]
        detail = json.loads(self.snapshot.detail(detail_id))
        fixture = {"first": first, "second": second, "filtered": filtered, "detail": detail, "detail_id": detail_id}
        fetch = "\nconst results=" + json.dumps(fixture, ensure_ascii=False) + r""";
const calls=[];
const fetch=async(url,opts)=>{
 calls.push(url);
 const u=new URL(url,'http://localhost');
 if(u.pathname==='/api/status')return {ok:true,json:async()=>({records:1,configs:[]})};
 if(u.pathname.startsWith('/api/dashboard/detail/')){
  assert.equal(decodeURIComponent(u.pathname.split('/').at(-1)),results.detail_id);
  assert.equal(u.searchParams.get('generation'),results.first.generation);
  return {ok:true,json:async()=>results.detail};
 }
 if(u.pathname==='/api/dashboard'){
  const page=u.searchParams.get('page'),doc=u.searchParams.get('document');
  return {ok:true,json:async()=>doc==='driver_license'?results.filtered:page==='2'?results.second:results.first};
 }
 throw new Error('Unexpected fetch '+url);
};
const assert=require('node:assert/strict');
"""
        html = render([], server_mode=True)
        self.assertIn("const DATA=[];", html)
        script = re.findall(r"<script>(.*?)</script>", html, re.S)[-1]
        assertions = r"""
const flush=()=>new Promise(resolve=>setImmediate(resolve));
const ids=()=>[...$('cases').innerHTML.matchAll(/data-detail="([^"]+)"/g)].map(m=>m[1]);
(async()=>{
 await flush();
 assert.deepEqual(ids(),results.first.cases.rows.map(r=>r.id));
 assert.equal($('bothSuccess').textContent,pct(results.first.stats.matrix[0],results.first.stats.total));
 assert.equal($('dataStatus').textContent,`전체 결과 ${results.first.options.records.toLocaleString()}건`);
 assert.equal(calls.filter(url=>url.includes('/detail/')).length,0);
 await $('caseNext').handlers.click();await flush();
 assert.deepEqual(ids(),results.second.cases.rows.map(r=>r.id));assert.equal(casePage,2);
 $('documentFilter').value='driver_license';$('documentFilter').handlers.change({target:$('documentFilter')});
 await flush();
 assert.deepEqual(ids(),results.filtered.cases.rows.map(r=>r.id));assert.equal(casePage,1);
 assert.equal($('bothSuccess').textContent,pct(results.filtered.stats.matrix[0],results.filtered.stats.total));
 assert.equal(calls.filter(url=>url.includes('/detail/')).length,0);
 await openDetail(results.detail_id);
 assert.ok($('detailDialog').open);
 assert.ok($('detailBody').innerHTML.includes('신분증 종류'));
 assert.equal(calls.filter(url=>url.includes('/detail/')).length,1);
 renderDetail({...results.detail,imageAvailable:false});
 assert.ok($('detailBody').innerHTML.includes('이미지 없음'));
 assert.ok(!$('detailBody').innerHTML.includes('/api/images/'));
 assert.ok($('detailBody').innerHTML.includes('신분증 종류'));
 renderDetail({...results.detail,imageAvailable:true});
 assert.ok($('detailBody').innerHTML.includes('이미지 다운로드'));
 renderDetail({...results.detail,imageAvailable:true,imageSource:'id_card'});
 assert.ok($('detailBody').innerHTML.includes('신분증 제출 이미지'));
 assert.equal(DATA.length,0);
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
        self.javascript(script, assertions, fetch=fetch)


if __name__ == "__main__":
    unittest.main()
