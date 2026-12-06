import http from 'k6/http';
import { check, sleep } from 'k6';

export const options = {
  scenarios: { local_baseline: { executor: 'constant-vus', vus: 3, duration: '30s' } },
  thresholds: {
    http_req_failed: ['rate<0.01'],
    checks: ['rate>0.99'],
    'http_req_duration{endpoint:health}': ['p(95)<500'],
    'http_req_duration{endpoint:ops}': ['p(95)<1000'],
    'http_req_duration{endpoint:executive}': ['p(95)<1000'],
    'http_req_duration{endpoint:live}': ['p(95)<1000'],
  },
};
const base = __ENV.BASE_URL || 'http://127.0.0.1:8765';
export function setup() {
  const response = http.post(`${base}/api/auth/login`, JSON.stringify({username:'admin',password:'admin'}),
    {headers:{'Content-Type':'application/json'}, tags:{endpoint:'login'}});
  if (response.status !== 200) throw new Error(`Local test login failed (${response.status})`);
  return { token: response.json('token') };
}
export default function(data) {
  for (const [endpoint, path] of [['health','/health'],['ops','/reports/ops'],
      ['executive','/reports/executive'],['live','/stats/live']]) {
    const response = http.get(`${base}${path}`, {
      headers: {Authorization:`Bearer ${data.token}`}, tags:{endpoint}, timeout:'10s',
    });
    check(response, { [`${endpoint} status 200`]: r => r.status === 200,
      [`${endpoint} valid JSON`]: r => { try { return r.json() !== null; } catch { return false; } } });
  }
  sleep(0.2);
}
export function handleSummary(data) {
  return { [__ENV.SUMMARY_PATH || 'artifacts/local-testing/k6-summary.json']: JSON.stringify(data, null, 2) };
}
