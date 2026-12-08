import {
  emailError,
  passwordError,
  registerErrorMessage,
  resetErrorMessage,
} from "@/features/session/auth-logic";
import { ApiError } from "@/lib/errors";

describe("auth logic", () => {
  it("checks email and password", () => {
    expect(emailError("")).toBeTruthy();
    expect(emailError("a@b.co")).toBeUndefined();
    expect(passwordError("short")).toBeTruthy();
    expect(passwordError("eightchr")).toBeUndefined();
  });

  it("explains registration failures", () => {
    expect(
      registerErrorMessage(new ApiError(400, { detail: "REGISTER_USER_ALREADY_EXISTS" })),
    ).toMatch(/already exists/);
    expect(
      registerErrorMessage(
        new ApiError(400, { detail: { code: "REGISTER_INVALID_PASSWORD", reason: "Too common." } }),
      ),
    ).toBe("Too common.");
    expect(
      registerErrorMessage(new ApiError(400, { detail: "Invalid or expired invite code." })),
    ).toBe("Invalid or expired invite code.");
    expect(registerErrorMessage(new ApiError(403, {}))).toMatch(/turned off/);
  });

  it("explains reset failures", () => {
    expect(resetErrorMessage(new ApiError(400, { detail: "RESET_PASSWORD_BAD_TOKEN" }))).toMatch(
      /no longer valid/,
    );
    expect(
      resetErrorMessage(
        new ApiError(400, {
          detail: { code: "RESET_PASSWORD_INVALID_PASSWORD", reason: "Too short." },
        }),
      ),
    ).toBe("Too short.");
  });
});
