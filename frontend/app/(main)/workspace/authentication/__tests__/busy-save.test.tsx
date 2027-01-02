/** A save refused because another one is still being saved leaves the admin's choices on the page, to try again. */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { Theme } from "@radix-ui/themes";
import "@/lib/__tests__/test-i18n";

const api = vi.hoisted(() => ({
  getAuthMethods: vi.fn(),
  updateAuthMethods: vi.fn(),
}));
const none = vi.hoisted(() => async () => null);
vi.mock("../api", () => ({
  AuthMethodsApi: {
    getAuthMethods: api.getAuthMethods,
    updateAuthMethods: api.updateAuthMethods,
    getSignInRemovalStatus: none,
  },
  AuthConfigApi: {
    getGoogleConfig: none,
    getMicrosoftConfig: none,
    getSamlConfig: none,
  },
  SmtpApi: { checkSmtpConfigured: async () => true },
}));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
}));
vi.mock("@/lib/store/user-store", () => ({
  useUserStore: (selector: (s: object) => unknown) => selector({}),
  selectIsAdmin: () => true,
  selectIsProfileInitialized: () => true,
  selectRefreshedIsAdmin: () => true,
}));
vi.mock("../components/configure-panel", () => ({
  ConfigurePanel: () => null,
}));

import AuthenticationPage from "../authenticationPage";

beforeEach(() => {
  vi.resetAllMocks();
  api.getAuthMethods.mockResolvedValue({
    authMethods: [
      { order: 1, allowedMethods: [{ type: "password" }, { type: "otp" }] },
    ],
  });
});
afterEach(() => cleanup());

function switchOf(label: string): HTMLElement {
  for (const found of screen.getAllByRole("switch")) {
    for (
      let row = found.parentElement;
      row && row.querySelectorAll('[role="switch"]').length === 1;
      row = row.parentElement
    ) {
      if (within(row).queryByText(label)) return found;
    }
  }
  throw new Error(`no switch for ${label}`);
}
const isOn = (label: string) =>
  switchOf(label).getAttribute("aria-checked") === "true";

describe(
  "saving the sign-in methods while another change is being saved",
  { timeout: 30_000 },
  () => {
    it("keeps what the admin chose, ready to save again", async () => {
      api.updateAuthMethods.mockRejectedValue({
        type: "SERVER_ERROR",
        statusCode: 503,
        message:
          "Another change is still being saved, so nothing was changed. Try again in a moment.",
      });
      render(
        <Theme>
          <AuthenticationPage />
        </Theme>,
      );
      fireEvent.click(
        (await screen.findAllByRole("button", { name: /Edit/ }))[0]!,
      );
      await vi.waitFor(() => expect(isOn("One-Time Password")).toBe(true), {
        timeout: 10_000,
      });
      fireEvent.click(switchOf("One-Time Password"));
      fireEvent.click(screen.getByRole("button", { name: /Save/ }));
      await vi.waitFor(
        () => expect(api.updateAuthMethods).toHaveBeenCalledTimes(1),
        { timeout: 10_000 },
      );
      await vi.waitFor(
        () =>
          expect(
            screen
              .getByRole("button", { name: /Save/ })
              .hasAttribute("disabled"),
          ).toBe(false),
        { timeout: 10_000 },
      );
      expect(isOn("One-Time Password")).toBe(false);
      expect(isOn("Password")).toBe(true);
    });
  },
);
