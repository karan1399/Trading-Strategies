import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildChartTradeBubbles,
  computeBubbleAnchors,
  computeBubbleRadius,
  normalizeRawBubblePrints,
} from '../ui/src/utils/tradeBubbles.ts';

test('big orders strictly produce larger bubbles across sqrt, linear, and log scale modes', () => {
  const notionals = [25_000, 100_000, 500_000, 2_000_000, 10_000_000];
  const anchors = computeBubbleAnchors(notionals, 25_000);

  for (const mode of ['sqrt', 'linear', 'log']) {
    const radii = notionals.map((usd) => computeBubbleRadius(usd, anchors, mode, 14));
    for (let i = 1; i < radii.length; i++) {
      assert.ok(
        radii[i] > radii[i - 1],
        `${mode}: expected r(${notionals[i]})=${radii[i]} > r(${notionals[i - 1]})=${radii[i - 1]}`,
      );
    }
    const minArea = Math.PI * radii[0] ** 2;
    const maxArea = Math.PI * radii[radii.length - 1] ** 2;
    assert.ok(maxArea / minArea >= 10, `${mode}: expected >=10x area separation, got ${(maxArea / minArea).toFixed(1)}x`);
  }
});

test('quiet sessions do not inflate small prints to mega-whale radius', () => {
  const quietTotals = [26_000, 31_000, 38_000, 44_000];
  const anchors = computeBubbleAnchors(quietTotals, 25_000);
  const rMaxQuiet = computeBubbleRadius(44_000, anchors, 'sqrt', 14);
  assert.ok(anchors.hiRef >= 25_000 * 18, 'hiRef must enforce cross-session floor');
  assert.ok(rMaxQuiet < 14, `quiet $44k bubble must stay modest (<14px), got ${rMaxQuiet}`);
});

test('normalizeRawBubblePrints merges CoinGlass largeTrades and live deepTrades without double-counting', () => {
  const nowSec = 1_797_300_000;
  const normalized = normalizeRawBubblePrints(
    [
      // Duplicate of deepTrade below (+2s, same price, same side, ~same USD)
      { id: 'cg-dup', ts: nowSec + 2, price: 45320.0, usd: 218_000, side: 'sell', exchange: 'Binance' },
      // Distinct historical CoinGlass whale print
      { id: 'cg-hist', ts: nowSec - 3600, price: 45800.0, usd: 1_850_000, side: 'buy', exchange: 'OKX' },
    ],
    [
      {
        id: 'dt-1',
        t: nowSec * 1000,
        sym: 'BTC',
        venue: 'binance',
        side: 'sell',
        price: 45322.0,
        usd: 220_000,
        zScore: 6.4,
        ticksCount: 42,
        depthUsd: 500_000,
        tag: 'SWEEP',
      },
      // Other symbol should be excluded
      { id: 'dt-eth', t: nowSec * 1000, sym: 'ETH', venue: 'binance', side: 'buy', price: 3200, usd: 90_000 },
    ],
    'BTC',
  );

  assert.equal(normalized.length, 2);
  const ids = normalized.map((n) => n.id);
  assert.ok(ids.includes('dt-1'));
  assert.ok(ids.includes('cg-hist'));
  assert.ok(!ids.includes('cg-dup'));
  assert.ok(!ids.includes('dt-eth'));
});

test('buildChartTradeBubbles clusters same-slice prints, computes split delta, and detects ABSORBED/BATTLE walls', () => {
  const t0 = 1_797_300_000;
  const bubbles = buildChartTradeBubbles(
    [
      // Cluster 1: Heavy two-sided wall fight at 3720 (Buy $600k + Sell $420k near a resting $1.2M Ask wall)
      { id: 'b1', tsSec: t0 + 10, price: 3720.1, usd: 600_000, side: 'buy', exchange: 'Binance' },
      { id: 's1', tsSec: t0 + 25, price: 3720.2, usd: 420_000, side: 'sell', exchange: 'OKX' },
      // Cluster 2: Clean aggressive one-sided sweep at 3705 ($180k sell) away from walls
      { id: 's2', tsSec: t0 + 1200, price: 3705.0, usd: 180_000, side: 'sell', exchange: 'Binance', ticksCount: 18, tag: 'SWEEP' },
    ],
    [{ price: 3720.5, side: 'ask', usd: 1_200_000, remainingUsd: 1_200_000 }],
    {
      tfSec: 1800,
      firstBarSec: t0 - 3600,
      lastBarSec: t0 + 1800,
      minUsd: 25_000,
      exchangeFilter: 'all',
      priceStep: 0.1,
      curAtr: 4.0,
      barW: 14,
      scaleMode: 'sqrt',
    },
  );

  assert.equal(bubbles.length, 2);
  // Sorted ascending by radiusPx, so smaller sweep comes first and huge absorbed battle cluster draws on top
  const sweepBubble = bubbles[0];
  const wallBubble = bubbles[1];

  assert.equal(sweepBubble.tag, 'SWEEP');
  assert.equal(sweepBubble.totalUsd, 180_000);
  assert.equal(sweepBubble.side, 'sell');

  assert.equal(wallBubble.tag, 'ABSORBED');
  assert.equal(wallBubble.totalUsd, 1_020_000);
  assert.equal(wallBubble.buyUsd, 600_000);
  assert.equal(wallBubble.sellUsd, 420_000);
  assert.equal(wallBubble.netDeltaUsd, 180_000);
  assert.equal(wallBubble.fillCount, 2);
  assert.ok(wallBubble.wallUsd >= 1_200_000);
  assert.ok(wallBubble.radiusPx > sweepBubble.radiusPx);
});
