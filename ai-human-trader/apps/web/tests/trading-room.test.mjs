import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { runnerImport } from 'vite';

Object.defineProperty(globalThis, 'localStorage', { value: { getItem: () => null }, configurable:true });
const { module:{TradingRoom,recentResults} } = await runnerImport('./src/TradingRoom.tsx');
const snapshot={
  mode:'desktop_continuous', execution_venue:'ninjatrader', instrument:'NQ', expiry:'2027-03',
  ninja_execution:{account:'Sim101',connected:true,quantity:1,pending:false},
  fresh:true, ai_ready:true, local_scan:{matches:5,active:true,error:false},
  charts:{'1m':[{time:123,open:100,high:120,low:90,close:115}]}, price:115,
  quant_engine:{enabled:true,registered:26,trained:4,filters:0,status:'ready'},
  entry_review_version:1, fixed_stop_ticks:30, fixed_target_ticks:30,
};
const entry={id:'abc',symbol:'NQH2027',side:'BUY',setup:'retest',execution_venue:'ninjatrader',
  execution_account:'Sim101',closed:true,gross_pnl_usd:150,exit_kind:'Take Profit',
  decided_at:'2026-12-24T11:12:00Z'};
const render=(extra={})=>renderToStaticMarkup(createElement(TradingRoom,{snapshot,language:'en',
  frame:'1m', status:'Watching',journal:{data:{entries:[entry]}},...extra}));
test('a visual station and a selectable card for all eight actual feeds, no execution buttons',()=>{
  const html=render();
  assert.equal((html.match(/class="tr-pilot /g)||[]).length,8);
  assert.equal((html.match(/class="tr-card /g)||[]).length,8);
  assert.match(html,/Logging only/);
  assert.match(html,/SL 30 · TP 30/);
  assert.match(html,/LIVE/);
  assert.match(html,/\+\$150.00/);
  assert.doesNotMatch(html,/Arm continuous trading|POST|No open positions/);
});
test('filter first page to same account and venue, exclude open or unknown results without dropping zero',()=>{
  const rows=[entry,{...entry,closed:false},{...entry,execution_account:'Other'},{...entry,symbol:'MNQH2027'},
    {...entry,execution_venue:'tradingview'}, {...entry,gross_pnl_usd:null}, {...entry,gross_pnl_usd:0},
    {...entry,gross_pnl_usd:-155,execution_venue:'ninjatrader_sim101'}];
  const out=recentResults(snapshot,rows);
  assert.deepEqual(out.points,[0,-155,-155,-5]);
  assert.equal(out.closed.length,3);
  assert.equal(out.gross,-5);
  assert.equal(recentResults({...snapshot,ninja_execution:{}},rows).gross,null);
  assert.equal(recentResults({...snapshot,execution_venue:'tradingview'},rows).gross,150);
});
test('disconnect hides every live indicator and stale results',()=>{
  const html=render({disconnected:true,status:'Disconnected'});
  assert.doesNotMatch(html,/class="tr-card ok|LIVE|150.00|115.00|Sim101|Logging only/);
  assert.match(html,/Journal paused/);
});
test('missing prices and scores stay unknown and pending bridge is not a confirmed open position',()=>{
  const html=render({language:'he',snapshot:{...snapshot,fresh:false,price:null,charts:{},
    ninja_execution:{...snapshot.ninja_execution,pending:true}},journal:{data:{entries:[]}}});
  assert.match(html,/ממתין לנרות מהפיד/);
  assert.match(html,/ממתין לאימות/);
  assert.doesNotMatch(html,/LIVE|\$0\.00|פוזיציה פתוחה/);
});
