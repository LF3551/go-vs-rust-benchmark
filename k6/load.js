// One endpoint per run. MODE=max: closed loop with VUS virtual users (peak throughput).
// MODE=rate: open loop at RATE requests per second (latency without coordinated omission).
import http from 'k6/http';
import { check } from 'k6';

const BASE = __ENV.BASE;
const ENDPOINT = __ENV.ENDPOINT;
const payload = ENDPOINT === 'analyze' ? open('/work/payload.json') : null;
const jsonHeaders = { headers: { 'Content-Type': 'application/json' } };

export const options = {
    discardResponseBodies: true,
    summaryTrendStats: ['avg', 'med', 'p(90)', 'p(95)', 'p(99)', 'p(99.9)', 'max'],
    scenarios: {
        main:
            __ENV.MODE === 'rate'
                ? {
                      executor: 'constant-arrival-rate',
                      rate: Number(__ENV.RATE),
                      timeUnit: '1s',
                      duration: __ENV.DURATION,
                      preAllocatedVUs: 300,
                      maxVUs: 2000,
                  }
                : { executor: 'constant-vus', vus: Number(__ENV.VUS || 64), duration: __ENV.DURATION },
    },
};

const rand = (max) => 1 + Math.floor(Math.random() * max);

export default function () {
    let res;
    if (ENDPOINT === 'get') {
        res = http.get(`${BASE}/orders/${rand(500000)}`);
    } else if (ENDPOINT === 'list') {
        res = http.get(`${BASE}/customers/${rand(10000)}/orders`);
    } else if (ENDPOINT === 'insert') {
        const body = JSON.stringify({ customer_id: rand(10000), items: rand(7), total_cents: 500 + rand(250000) });
        res = http.post(`${BASE}/orders`, body, jsonHeaders);
    } else {
        res = http.post(`${BASE}/analyze`, payload, jsonHeaders);
    }
    check(res, { ok: (r) => r.status === 200 || r.status === 201 });
}

export function handleSummary(data) {
    const m = data.metrics;
    const out = {
        requests: m.http_reqs.values.count,
        rps: m.http_reqs.values.rate,
        failed: m.http_req_failed.values.rate,
        checks_failed: m.checks ? m.checks.values.fails : 0,
        dropped: m.dropped_iterations ? m.dropped_iterations.values.count : 0,
        latency_ms: m.http_req_duration.values,
    };
    return { [__ENV.SUMMARY]: JSON.stringify(out) };
}
