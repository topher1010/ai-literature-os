'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { renderSuggestionCard, decisionText, escape } = require('./topic-card');

const addRow = {
  id: '11111111-2222-3333-4444-555555555555', kind: 'add', theme_key: 'tendon-aging', draft_hash: 'a'.repeat(64),
  draft: { label: 'Tendon aging <loading>', promptLine: 'Tendons & loading; "registries" LOW.', searches: [{ label: 'Tendon <age>', term: '"tendon stiffness*"[tiab] AND (aging[tiab])' }] },
  trigger_pmids: ['1', '2', '3', '4'],
  evidence: {
    papers: [{ pmid: '1', title: 'Paper <script>alert(1)</script>' }, { pmid: '2', title: 'Second' }, { pmid: '3' }, { pmid: 'not-a-pmid', title: 'Odd' }],
    weeklyVolume: 6.4,
    sample: { random: { summary: { scored: 45, atOrAbove45: 3, top: [{ pmid: '9', relevance: 6.5, title: 'Top "quoted"' }] } }, anchors: { summary: { top: [{ pmid: '1', relevance: 7, title: 'Anchor' }] } } },
  },
};

test('add card: headline numbers, buttons, and every string escaped', () => {
  const html = renderSuggestionCard(addRow, escape);
  assert.match(html, /You’ve added <strong>4<\/strong> papers on <strong>Tendon aging &lt;loading&gt;<\/strong> that no search covers\. Add a weekly search\? About 6 papers a week; in a sample of 45, 3 would have shown at 4\.5 or above\./);
  assert.ok(!html.includes('<script>'), 'script tag escaped');
  assert.match(html, /Paper &lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.match(html, /Tendons &amp; loading; &quot;registries&quot; LOW\./);
  assert.match(html, /<code>&quot;tendon stiffness\*&quot;\[tiab\] AND \(aging\[tiab\]\)<\/code>/);
  assert.match(html, /Top &quot;quoted&quot;/);
  assert.match(html, /data-action="add"/);
  assert.match(html, /data-action="not-now"/);
  assert.match(html, /data-action="never"/);
  assert.match(html, /data-id="11111111-2222-3333-4444-555555555555"/);
  assert.match(html, new RegExp(`data-hash="${'a'.repeat(64)}"`));
  assert.match(html, /href="https:\/\/pubmed\.ncbi\.nlm\.nih\.gov\/1\/"/);
  assert.ok(!html.includes('pubmed.ncbi.nlm.nih.gov/not-a-pmid'), 'non-numeric PMIDs get no link');
  assert.match(html, /Your papers under the draft prompt/);
});

test('fade card: reviewed count and months, Fade/Keep/Never ask', () => {
  const html = renderSuggestionCard({
    id: 'f', kind: 'fade', topic_id: 'wearable-activity', draft_hash: 'b'.repeat(64),
    draft: { label: 'Wearables & activity', promptLine: 'x', searches: [{ label: 'L', term: 't' }] },
    trigger_pmids: ['7'], evidence: { exposures: 12, window: { days: 183 }, examples: [] },
  });
  assert.match(html, /No saves on <strong>Wearables &amp; activity<\/strong> across 12 reviewed papers in 6 months\. Move it to lower priority\?/);
  assert.match(html, />Fade</);
  assert.match(html, />Keep</);
  assert.match(html, />Never ask</);
  assert.match(html, /data-kind="fade"/);
});

test('degrades without evidence: falls back to trigger_pmids and omits missing numbers', () => {
  const html = renderSuggestionCard({ id: 'x', kind: 'add', draft_hash: 'c'.repeat(64), draft: { label: 'L' }, trigger_pmids: ['5', '6', '7'], evidence: null });
  assert.match(html, /added <strong>3<\/strong> papers on <strong>L<\/strong>/);
  assert.ok(!html.includes('About'));
  assert.ok(!html.includes('NaN'));
  assert.match(html, /PMID 5/);
});

test('decisionText covers every action', () => {
  for (const a of ['add', 'fade', 'not-now', 'keep', 'never']) assert.ok(decisionText(a, 'add').length > 5);
  assert.match(decisionText('never', 'fade'), /topic/);
});
