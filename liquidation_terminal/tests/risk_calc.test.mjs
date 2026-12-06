import assert from 'node:assert/strict';
import test from 'node:test';
import { DEFAULT_RISK_CONFIG as defaults, sizeSignal, riskState } from '../ui/src/utils/riskCalc.ts';
const size = (side=1, entry=100, stop=99, target=110, probability=.7, cfg=defaults, open=0, distance=undefined) =>
  sizeSignal(side, entry, stop, target, probability, distance, cfg, open);

test('local long and short sizing use actual stop distance and never exceed 1% equity', () => {
  for (const equity of [.01, 10, 5000]) {
    for (const result of [size(1,100,99,110,.7,{...defaults,equity,equityRiskCeiling:1,perTradeRiskUsd:1000}),
      size(-1,100,101,90,.7,{...defaults,equity,equityRiskCeiling:1,perTradeRiskUsd:1000})]) {
      assert.equal(result.approved,true);
      assert.ok(result.riskUsd <= equity*.01);
      assert.equal(result.riskUsd, result.size);
    }
  }
});

test('invalid or wrong-side prices cannot pass the local risk gate', () => {
  for (const result of [size(1,100,101,110),size(1,100,99,90),size(-1,100,99,90),
    size(-1,100,101,110),size(1,100,100,110),size(1,100,99,110,NaN),size(1,100,99,110,1.5),
    size(1,Infinity,99,110),size(0),size(1,100,99,110,.7,defaults,0,.01)]) {
    assert.equal(result.approved,false);
    assert.ok(result.rejectReason);
  }
});

test('invalid equity/risk configuration and excess positions fail closed', () => {
  for (const equity of [0,-1,NaN,Infinity]) assert.equal(size(1,100,99,110,.7,{...defaults,equity}).approved,false);
  for (const key of Object.keys(defaults)) assert.equal(size(1,100,99,110,.7,{...defaults,[key]:NaN}).approved,false);
  assert.equal(size(1,100,99,110,.7,defaults,2).approved,false);
  assert.equal(size(1,100,99,110,.7,defaults,NaN).approved,false);
  assert.equal(size(1,100,99,110,.7,{...defaults,exposureCapPct:.01}).approved,false);
});

test('drawdown and invalid account inputs halt the local guard', () => {
  assert.equal(riskState(defaults,-1000,0,5000).halted,true);
  assert.equal(riskState(defaults,0,100,5000).halted,false);
  assert.equal(riskState({...defaults,equity:NaN},0,0,5000).halted,true);
  assert.equal(riskState({...defaults,equity:0},0,0,5000).halted,true);
});
