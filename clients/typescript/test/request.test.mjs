import assert from "node:assert/strict";
import test from "node:test";
import { createHarborClient } from "../src/index.ts";

function clientAnswering(response) {
  return createHarborClient({ baseUrl: "https://example.test", fetchImpl: async () => response });
}

test("delete resolves to undefined when the API answers 204 without a body", async () => {
  const api = clientAnswering(new Response(null, { status: 204 }));
  assert.equal(await api.delete("/v1/admin/groups/grp_1"), undefined);
});

test("delete returns the JSON body when the API accepts a job", async () => {
  const api = clientAnswering(Response.json({ job_id: "job_1" }, { status: 202 }));
  assert.deepEqual(await api.delete("/v1/admin/connections/demo/docs"), { job_id: "job_1" });
});
