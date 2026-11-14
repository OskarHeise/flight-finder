const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const html=fs.readFileSync('index.html','utf8');
function setup(){
 const elements=new Map();
 function element(id=''){
  return {id,value:'',textContent:'',innerHTML:'',checked:false,disabled:false,hidden:false,style:{},dataset:{},classList:{toggle(){}},append(){},replaceChildren(){},scrollIntoView(){}};
 }
 for(const match of html.matchAll(/\bid="([^"]+)"/g)){const el=element(match[1]);assert(!elements.has(el.id),'duplicate HTML id');elements.set(el.id,el);}
 for(const [id,value] of Object.entries({origins:'VCE, TSF',destinations:'BCN',min:'3',max:'7',radius:'150',side:'origins'}))elements.get(id).value=value;
 const presets=[7,30,90].map(n=>Object.assign(element(),{dataset:{days:String(n)}}));
 let job=null;const intervals=[];const storage=new Map();
 const context=vm.createContext({console,Date,Intl,Set,Map,JSON,Number,String,Math,Error,Promise,URLSearchParams,
  window:{},document:{hidden:false,getElementById:id=>{assert(elements.has(id),'missing HTML control: '+id);return elements.get(id)},querySelectorAll:()=>presets,createElement:()=>element(),createDocumentFragment:()=>element(),addEventListener(){}},
  localStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)},setInterval:fn=>intervals.push(fn),setTimeout,
  fetch:async(url,options)=>{
   let body;
   if(url==='/api/airports')body=[];
   else if(url==='/api/estimate')body={tasks:1,cached:0,minimum_seconds:0};
   else if(url==='/api/searches'&&options?.method==='POST')body=job={id:'qa',status:'complete',done:1,total_tasks:1,cached:0,total_results:0,results:[],best_price:null};
   else if(url==='/api/searches')body=[];
   else body=job;
   return {ok:true,json:async()=>body};
  }});
 vm.runInContext(fs.readFileSync('static/app.js','utf8'),context);
 return {elements,context,presets,intervals};
}
test('initial date range covers seven days and airport controls swap',()=>{
 const {elements:e}=setup();assert.equal((new Date(e.get('end').value)-new Date(e.get('start').value))/86400000,6);
 e.get('swap').onclick();assert.equal(e.get('origins').value,'BCN');assert.equal(e.get('destinations').value,'VCE, TSF');
 e.get('one').onclick();assert.equal(e.get('stay').hidden,true);e.get('round').onclick();assert.equal(e.get('stay').hidden,false);
});
test('30-day shortcut sets an inclusive departure window',()=>{
 const {elements:e,presets}=setup();presets[1].onclick();assert.equal((new Date(e.get('end').value)-new Date(e.get('start').value))/86400000,29);
});
test('search restores button and presents completed metrics',async()=>{
 const {elements:e}=setup();await e.get('search').onclick();assert.equal(e.get('search').disabled,false);assert.equal(e.get('completion').textContent,'100%');assert.equal(e.get('eta').textContent,'Completata');assert.equal(e.get('next').disabled,true);assert.equal(e.get('resume').disabled,true);
});
test('provider text is escaped in flight cards',()=>{
 const {context}=setup();const result=vm.runInContext(`card({kind:'oneway',price:49,origin:'<script>',destination:'BCN',date:'2026-12-14',airlines:['<img onerror="bad">'],stops:0,segments:[],url:'https://www.google.com/travel/flights',found_at:'2026-11-14T12:00:00Z'})`,context);
 assert(!result.includes('<script>'));assert(!result.includes('<img'));assert(result.includes('&lt;script&gt;'));assert(result.includes('49'));
});
