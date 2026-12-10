// ~50 запросов/с в течение 60 с. Порог правила HighRequestRate — 20 запросов/с.
// Запуск: k6 run load-test.js
import http from "k6/http";
import { check } from "k6";

const BASE_URL = __ENV.BASE_URL || "http://localhost:8000";

export const options = {
  scenarios: {
    steady_load: {
      executor: "constant-arrival-rate",
      rate: 50,
      timeUnit: "1s",
      duration: "60s",
      preAllocatedVUs: 20,
      maxVUs: 100,
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    http_req_duration: ["p(95)<500"],
  },
};

export default function () {
  if (Math.random() < 0.8) {
    const res = http.get(`${BASE_URL}/messages`);
    check(res, { "GET /messages 200": (r) => r.status === 200 });
  } else {
    const res = http.post(
      `${BASE_URL}/messages`,
      JSON.stringify({ author: "k6", text: "нагрузочное сообщение" }),
      { headers: { "Content-Type": "application/json" } }
    );
    check(res, { "POST /messages 200": (r) => r.status === 200 });
  }
}
