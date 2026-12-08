import {
  activeKeys,
  EMPTY_PROJECT,
  initials,
  ownerLinkLabel,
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
