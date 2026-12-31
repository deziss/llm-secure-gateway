import { fillSnippetKey, snippetsQuery } from "@/features/projects/api";
import {
  activeKeys,
  EMPTY_PROJECT,
  initials,
  keyLimitSummary,
  limitToText,
  ownerLinkLabel,
  parseLimit,
  parseModels,
  projectBody,
  projectToForm,
  validateProject,
} from "@/features/projects/projects-logic";

describe("projects logic", () => {
  it("requires an ID only on create", () => {
    expect(validateProject({ ...EMPTY_PROJECT, name: "A" }, true).id).toBeTruthy();
    expect(validateProject({ ...EMPTY_PROJECT, name: "A" }, false).id).toBeUndefined();
  });

  it("bounds max keys to 1..100", () => {
    const v = (maxKeys: string) =>
      validateProject({ ...EMPTY_PROJECT, id: "p", name: "A", maxKeys }, true).maxKeys;
    expect(v("0")).toBeTruthy();
    expect(v("101")).toBeTruthy();
    expect(v("1.5")).toBeTruthy();
    expect(v("1")).toBeUndefined();
    expect(v("100")).toBeUndefined();
  });

  it("omits id and is_active from the right bodies", () => {
    const create = projectBody(
      { ...EMPTY_PROJECT, id: " p1 ", name: " Acme ", maxKeys: "7" },
      true,
    );
    expect(create.id).toBe("p1");
    expect(create.name).toBe("Acme");
    expect(create.max_keys).toBe(7);
    expect("is_active" in create).toBe(false);
    const edit = projectBody(
      { ...EMPTY_PROJECT, isActive: false, maxKeys: "3", monthlyBudget: "150.5" },
      false,
    );
    expect("id" in edit).toBe(false);
    expect(edit.is_active).toBe(false);
    expect(edit.monthly_budget_usd).toBe(150.5);
    expect(create.monthly_budget_usd).toBeNull();
  });

  it("validates and round-trips monthly_budget_usd", () => {
    const err = (monthlyBudget: string) =>
      validateProject({ ...EMPTY_PROJECT, id: "p", name: "A", monthlyBudget }, true).monthlyBudget;
    expect(err("")).toBeUndefined();
    expect(err("0")).toBeUndefined();
    expect(err("25.75")).toBeUndefined();
    expect(err("-5")).toBeTruthy();
    expect(err("abc")).toBeTruthy();

    const baseOwner = {
      id: "p1",
      type: "project" as const,
      name: "Acme",
      email: null,
      description: null,
      block_endpoints: true,
      is_active: true,
      max_keys: 5,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: null,
    };
    expect(projectToForm({ ...baseOwner, monthly_budget_usd: null }).monthlyBudget).toBe("");
    expect(projectToForm({ ...baseOwner, monthly_budget_usd: 99 }).monthlyBudget).toBe("99");
  });

  it("describes the linked user, and nothing when the API omits user_id", () => {
    const emails = new Map([["u1", "a@b.co"]]);
    expect(ownerLinkLabel({}, "u1", emails)).toBeNull();
    expect(ownerLinkLabel({ user_id: null }, "u1", emails)).toBe("Service · no linked user");
    expect(ownerLinkLabel({ user_id: "u1" }, "u1", emails)).toBe("Linked to you");
    expect(ownerLinkLabel({ user_id: "u2" }, "u1", emails)).toBe("User: u2");
    expect(ownerLinkLabel({ user_id: "u1" }, "u9", emails)).toBe("User: a@b.co");
  });

  it("builds avatar initials", () => {
    expect(initials("Acme Labs")).toBe("AL");
    expect(initials("solo")).toBe("SO");
    expect(initials("  ")).toBe("?");
  });

  it("keeps only active keys and parses model lists", () => {
    expect(activeKeys([{ is_active: true }, { is_active: false }])).toHaveLength(1);
    expect(parseModels(" gpt-4o, ,*, ")).toEqual(["gpt-4o", "*"]);
  });
});

describe("project rate limits", () => {
  it("treats blank as inherit and 0 as unlimited", () => {
    expect(parseLimit("")).toBeNull();
    expect(parseLimit("  ")).toBeNull();
    expect(parseLimit("0")).toBe(0);
    expect(parseLimit("120")).toBe(120);
    expect(parseLimit("12.5")).toBeNull();
    expect(parseLimit("-1")).toBeNull();
    expect(parseLimit("abc")).toBeNull();
    expect(limitToText(null)).toBe("");
    expect(limitToText(undefined)).toBe("");
    expect(limitToText(0)).toBe("0");
  });

  it("sends every limit on save so a cleared box hands the project back to the default", () => {
    const body = projectBody(
      { ...EMPTY_PROJECT, id: "p1", name: "P", rateLimitRpm: "300", maxConcurrency: "0" },
      false,
    );
    expect(body.rate_limit_rpm).toBe(300);
    expect(body.rate_limit_tpm).toBeNull();
    expect(body.max_concurrency).toBe(0);
  });

  it("rejects a non-whole limit before saving", () => {
    const errs = validateProject(
      { ...EMPTY_PROJECT, name: "P", rateLimitTpm: "1.5", maxConcurrency: "-3" },
      false,
    );
    expect(errs.rateLimitTpm).toBeTruthy();
    expect(errs.maxConcurrency).toBeTruthy();
    expect(errs.rateLimitRpm).toBeUndefined();
  });

  it("round-trips a project's limits through the form", () => {
    const owner = {
      id: "p1",
      type: "project" as const,
      name: "P",
      email: null,
      description: null,
      block_endpoints: true,
      is_active: true,
      max_keys: 5,
      created_at: "",
      updated_at: null,
      rate_limit_rpm: 600,
      rate_limit_tpm: null,
    };
    const form = projectToForm(owner);
    expect(form.rateLimitRpm).toBe("600");
    expect(form.rateLimitTpm).toBe("");
  });

  it("shows what a key is held to, marking anything inherited", () => {
    const owner = { rate_limit_rpm: 600, rate_limit_tpm: 100000, max_concurrency: null };
    expect(
      keyLimitSummary({ rate_limit_rpm: 60, rate_limit_tpm: null, max_concurrency: null }, owner),
    ).toEqual({ parts: ["60 rpm", "100000 tpm"], inherited: true });
    expect(
      keyLimitSummary({ rate_limit_rpm: 60, rate_limit_tpm: 0, max_concurrency: 3 }, owner),
    ).toEqual({ parts: ["60 rpm", "0 tpm", "3 in flight"], inherited: false });
    expect(
      keyLimitSummary({ rate_limit_rpm: null, rate_limit_tpm: null, max_concurrency: null }, {}),
    ).toBeNull();
  });
});

describe("client snippets", () => {
  it("never puts the API key in the request, and fills it in locally", async () => {
    const fetchMock = vi.fn(
      async (_url: RequestInfo | URL) =>
        new Response(JSON.stringify({ curl_openai: "Bearer __LLM_GATEWAY_KEY__" }), {
          headers: { "content-type": "application/json" },
        }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { queryFn } = snippetsQuery("m");
    const data = await (queryFn as unknown as () => Promise<{ curl_openai: string }>)();
    vi.unstubAllGlobals();
    expect(String(fetchMock.mock.calls[0]?.[0])).toContain("key=__LLM_GATEWAY_KEY__");
    expect(fillSnippetKey(data, "llm-$&x").curl_openai).toBe("Bearer llm-$&x");
    expect(fillSnippetKey(data, "").curl_openai).toBe("Bearer YOUR_API_KEY");
  });
});
