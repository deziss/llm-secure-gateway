import type { GatewayUser } from "@/features/users/api";
import {
  assignableRoles,
  canEditUser,
  userPatch,
  validateEmail,
  validatePassword,
} from "@/features/users/users-logic";

const user = (over: Partial<GatewayUser>): GatewayUser => ({
  id: "x",
  email: "x@example.com",
  is_active: true,
  is_superuser: false,
  is_verified: true,
  role: "DEVELOPER",
  created_at: "2026-01-01T00:00:00Z",
  last_login: null,
  ...over,
});

describe("users logic", () => {
  it("lets admins edit everyone and managers only lower accounts", () => {
    const admin = { id: "a", role: "admin" };
    const manager = { id: "m", role: "manager" };
    expect(canEditUser(admin, user({ role: "ADMIN" }))).toBe(true);
    expect(canEditUser(manager, user({ role: "DEVELOPER" }))).toBe(true);
    expect(canEditUser(manager, user({ role: "MANAGER" }))).toBe(false);
    expect(canEditUser(manager, user({ role: "ADMIN" }))).toBe(false);
    expect(canEditUser(manager, user({ is_superuser: true }))).toBe(false);
  });

  it("limits managers to developer and viewer roles", () => {
    expect(assignableRoles({ id: "a", role: "admin" })).toHaveLength(4);
    expect(assignableRoles({ id: "m", role: "manager" })).toEqual(["DEVELOPER", "VIEWER"]);
  });

  it("sends only the changed fields", () => {
    expect(
      userPatch({ role: "VIEWER", is_active: true }, { role: "VIEWER", is_active: true }),
    ).toEqual({});
    expect(
      userPatch({ role: "VIEWER", is_active: true }, { role: "DEVELOPER", is_active: false }),
    ).toEqual({
      role: "DEVELOPER",
      is_active: false,
    });
  });

  it("validates email and password length", () => {
    expect(validateEmail("nope")).toBeTruthy();
    expect(validateEmail("a@b.co")).toBeUndefined();
    expect(validatePassword("1234567")).toBeTruthy();
    expect(validatePassword("12345678")).toBeUndefined();
  });
});
