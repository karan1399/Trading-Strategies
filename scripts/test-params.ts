import assert from "node:assert/strict";
import {
  parseInterval,
  toPageInterval,
  readIntervalParam,
  readSymParam,
  resolveInstrParam,
  clampLimit,
  instrumentKeyOK,
} from "../src/lib/cg/params";
import { LIQ_RANGE_ORDER } from "../src/lib/cg/liq-model";

// 1. Interval normalization (both m15 and 15m notations)
assert.equal(parseInterval("m15"), "m15");
assert.equal(parseInterval("15m"), "m15");
assert.equal(parseInterval("1h"), "h1");
assert.equal(parseInterval("H4"), "h4");
assert.equal(parseInterval("1d"), "d1");
assert.equal(parseInterval(null, "1h"), "h1");
assert.equal(parseInterval("bogus"), null);
assert.equal(toPageInterval("m15"), "15m");
assert.equal(toPageInterval("h1"), "1h");

// 2. readIntervalParam accepts both ?itv= and ?interval=
assert.equal(readIntervalParam(new URLSearchParams("itv=1h")), "h1");
assert.equal(readIntervalParam(new URLSearchParams("interval=15m")), "m15");
assert.equal(readIntervalParam(new URLSearchParams("interval=h4")), "h4");
assert.equal(readIntervalParam(new URLSearchParams("itv=bad")), null);
assert.equal(readIntervalParam(new URLSearchParams("")), "m15");

// 3. readSymParam accepts both ?sym= and ?symbol=, strips Exchange_/USDT cleanly without touching *USD FX pairs
assert.equal(readSymParam(new URLSearchParams("sym=eth")), "ETH");
assert.equal(readSymParam(new URLSearchParams("symbol=ETH")), "ETH");
assert.equal(readSymParam(new URLSearchParams("symbol=SOLUSDT")), "SOL");
assert.equal(readSymParam(new URLSearchParams("symbol=Binance_UNIUSDT")), "UNI");
assert.equal(readSymParam(new URLSearchParams("symbol=OKX_ETH-USDT-SWAP")), "ETH");
assert.equal(readSymParam(new URLSearchParams("symbol=Binance_1000PEPEUSDT")), "1000PEPE");
assert.equal(readSymParam(new URLSearchParams("symbol=EURUSD")), "EURUSD");
assert.equal(readSymParam(new URLSearchParams("")), "BTC");
assert.equal(readSymParam(new URLSearchParams(""), ""), "");

// 4. resolveInstrParam handles bare symbols, USDT pairs, and full exchange keys
assert.equal(resolveInstrParam(new URLSearchParams("sym=ETH")), "Binance_ETHUSDT");
assert.equal(resolveInstrParam(new URLSearchParams("symbol=SOL")), "Binance_SOLUSDT");
assert.equal(resolveInstrParam(new URLSearchParams("symbol=UNI")), "Binance_UNIUSDT");
assert.equal(resolveInstrParam(new URLSearchParams("sym=CL")), "Binance_CLUSDT");
assert.equal(resolveInstrParam(new URLSearchParams("symbol=ETHUSDT")), "Binance_ETHUSDT");
assert.equal(resolveInstrParam(new URLSearchParams("symbol=OKX_ETH-USDT-SWAP")), "OKX_ETH-USDT-SWAP");
assert.equal(resolveInstrParam(new URLSearchParams("")), "Binance_BTCUSDT");
assert.equal(instrumentKeyOK("OKX_ETH-USDT-SWAP"), true);
assert.equal(instrumentKeyOK("bad;key"), false);

// 5. clampLimit + LIQ_RANGE_ORDER (includes 14d)
assert.equal(clampLimit("5000", 300, 1000), 1000);
assert.equal(clampLimit("-5", 300, 1000), 300);
assert.deepEqual([...LIQ_RANGE_ORDER], ["3d", "7d", "14d", "30d"]);

console.log("[params unit-lock] all assertions passed");
