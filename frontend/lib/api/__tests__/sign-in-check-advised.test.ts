import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { apiClient } from "../axios-instance";
import { useToastStore } from "@/lib/store/toast-store";

// A sign-in change can be stored while the server cannot be sure nothing else changed beside it: the person is told,
// whichever page saved, and the page's own "saved" does not replace it.
describe("an answer that asks for the sign-in methods to be checked", () => {
  const adapter = apiClient.defaults.adapter;
  let body: unknown;
  beforeEach(() => {
    apiClient.defaults.adapter = async (config) => ({
      data: body,
      status: 200,
      statusText: "OK",
      headers: {},
      config,
    });
  });
  afterEach(() => {
    apiClient.defaults.adapter = adapter;
    useToastStore.getState().clearAll();
  });
  const warnings = () =>
    useToastStore.getState().toasts.filter((t) => t.variant === "warning");

  it("shows the warning with a way to the sign-in methods", async () => {
    body = { message: "stored", signInCheckAdvised: true };
    await apiClient.put("/x", {});
    expect(warnings()).toHaveLength(1);
    expect(warnings()[0]!.title).not.toContain("apiError.");
    expect(warnings()[0]!.action?.href).toBe("/workspace/authentication");
  });

  it("says nothing for any other answer", async () => {
    body = { message: "stored" };
    await apiClient.put("/x", {});
    expect(warnings()).toHaveLength(0);
  });
});
