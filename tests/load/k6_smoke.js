import http from 'k6/http';
import { check, sleep } from 'k6';

// Usage: k6 run -e BASE_URL=https://ai-job-matcher-api.onrender.com tests/load/k6_smoke.js
export const options = {
  stages: [
    { duration: '20s', target: 10 },
    { duration: '40s', target: 25 },
    { duration: '20s', target: 0 },
  ],
  thresholds: {
    http_req_failed: ['rate<0.02'],
    http_req_duration: ['p(95)<1500'],
  },
};

const BASE_URL = __ENV.BASE_URL || 'http://127.0.0.1:8000';

export default function () {
  const healthRes = http.get(`${BASE_URL}/health`);
  check(healthRes, {
    'health status is 200': (r) => r.status === 200,
    'health body ok': (r) => r.json('status') === 'ok',
  });

  // Verify unauthenticated requests to protected routes are rejected quickly
  const authGuardRes = http.get(`${BASE_URL}/resume`);
  check(authGuardRes, {
    'protected route returns 401': (r) => r.status === 401,
  });

  sleep(1);
}
