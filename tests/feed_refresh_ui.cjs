const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

async function check(file) {
  const source = fs.readFileSync(file, 'utf8');
  const helpers = source.slice(source.indexOf('  let refreshInFlight ='), source.indexOf('  if (navRefreshBtn) {', source.indexOf('  function setupRealtimeLiveStream()')));
  const old = { last_updated: '2026-11-03T10:00:00Z', jobs: [{ title: 'Old' }] };
  const latest = { last_updated: '2026-11-03T14:00:00Z', jobs: [{ title: 'New' }] };
  const empty = { last_updated: '2026-11-03T15:00:00Z', jobs: [] };
  let calls = [];
  const context = vm.createContext({
    URL, AbortController, setTimeout: (fn, ms) => ms === 3000 ? setImmediate(fn) : setTimeout(fn, ms), clearTimeout, setInterval,
    window: { location: { href: 'https://example.com/' } }, data: old, jobs: old.jobs, stats: {}, profile: {},
    document: { querySelectorAll: () => [], addEventListener() {} }, escapeHTML: value => value,
    navRefreshBtn: null, navRefreshIcon: null, navRefreshLabel: null,
    hasVerifiedPublicationTime: () => true, filterEligibleJobs: jobs => jobs, mergeSavedCustomJobs() {}, initStats() {}, updateFilterPillCounts() {},
    renderJobs() {}, renderCuratedFeed() {}, renderCompanySites() {}, renderAppliedJobs() {}, renderSpamJobs() {}, showToast() {}, console,
    fetch: async (endpoint, options) => {
      calls.push(endpoint);
      assert.equal(options.cache, 'no-store');
      return { ok: true, json: async () => endpoint.startsWith('https://raw.githubusercontent.com/') ? latest : old };
    }
  });
  const freshness = source.slice(source.indexOf('  function getJobFreshness('), source.indexOf('  const DOMAIN_EXPANSIONS'));
  vm.runInContext(freshness + helpers, context);
  assert.equal(context.chooseLatestFeed([old, latest]), latest);
  assert.equal(context.chooseLatestFeed([old, latest, empty]), empty);
  assert.equal(context.chooseLatestFeed([{ last_updated: 'invalid', jobs: [] }]), null);
  await context.refreshJobsLive(true);
  assert.equal(context.data.last_updated, latest.last_updated);
  assert.equal(context.jobs[0].title, 'New');
  assert.equal(calls.length, 2);
  assert.ok(calls.some(url => url.startsWith('./data.json?t=')));
  assert.ok(calls.some(url => url.startsWith('https://raw.githubusercontent.com/azij2023/jobmatcher/main/docs/data.json?t=')));

  // Empty newer snapshots must clear stale cards instead of reviving older jobs.
  context.fetch = async () => ({ ok: true, json: async () => empty });
  await context.refreshJobsLive(true);
  assert.equal(context.jobs.length, 0);

  // A manual refresh checks the published feed and tells the user when it changed.
  calls = [];
  context.data = old;
  const toasts = [];
  context.showToast = message => toasts.push(message);
  context.fetch = async endpoint => {
    calls.push(endpoint);
    return { ok: true, json: async () => endpoint.startsWith('https://raw.githubusercontent.com/') ? latest : old };
  };
  await context.refreshJobsLive(false);
  assert.equal(context.data.last_updated, latest.last_updated);
  assert.match(toasts.at(-1), /latest published feed/);
  assert.equal(calls.length, 2);

  // One unavailable host must not stop refresh when the other has a feed.
  context.data = old;
  context.fetch = async endpoint => {
    if (endpoint.startsWith('./')) throw new Error('Vercel unavailable');
    return { ok: true, json: async () => latest };
  };
  await context.refreshJobsLive(true);
  assert.equal(context.data.last_updated, latest.last_updated);

  context.data = old;
  context.fetch = async endpoint => {
    if (endpoint.startsWith('https://')) throw new Error('GitHub unavailable');
    return { ok: true, json: async () => old };
  };
  await context.refreshJobsLive(false);
  assert.match(toasts.at(-1), /No newer feed/);

  // An automatic tick must not launch overlapping requests while refresh is pending.
  const pending = [];
  context.fetch = endpoint => new Promise(resolve => pending.push(() => resolve({ ok: true, json: async () => latest })));
  const first = context.refreshJobsLive(true);
  await context.refreshJobsLive(true);
  assert.equal(pending.length, 2);
  pending.forEach(resolve => resolve());
  await first;
  console.log(`${file}: newest published feed, empty feed, host fallback and overlapping-refresh checks passed`);
}

(async () => {
  for (const file of ['app.js', 'docs/app.js']) await check(file);
})().catch(error => { console.error(error); process.exitCode = 1; });
