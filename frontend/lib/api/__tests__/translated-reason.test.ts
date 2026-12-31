import { AxiosError } from "axios";
import { describe, expect, it } from "vitest";
import { processError } from "../api-error";
import { translateReason } from "../translated-reasons";
import { i18n } from "@/lib/i18n";

describe("a server sentence with a registered reason code", () => {
  const said = (reasonCode: string) =>
    processError(
      new AxiosError(
        "x",
        "ERR_BAD_RESPONSE",
        undefined,
        {},
        {
          status: 503,
          statusText: "Service Unavailable",
          headers: {},
          config: {} as never,
          data: { error: { message: "the server sentence", reasonCode } },
        },
      ),
    ).message;

  it("is said from the locale, and every other is left as the server wrote it", () => {
    translateReason("a_reason_for_this_test", "apiError.signInCheckAdvised");
    expect(said("a_reason_for_this_test")).toBe(
      i18n.t("apiError.signInCheckAdvised"),
    );
    expect(said("another_reason")).toBe("the server sentence");
  });
});
