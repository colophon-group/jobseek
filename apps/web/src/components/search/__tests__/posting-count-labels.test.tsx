import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import "@/test-utils/lingui-mock";
import { ActivePostingCount } from "../posting-count-labels";

describe("posting count labels", () => {
  it("selects the singular fallback", () => {
    expect(render(<ActivePostingCount count={1} />).container.textContent).toBe("1 active job");
  });

  it("selects the plural fallback", () => {
    expect(render(<ActivePostingCount count={3333} />).container.textContent).toBe("3333 active jobs");
  });
});
