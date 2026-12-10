// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import MaSettingsButton from "./MaSettingsButton.jsx";

afterEach(cleanup);

describe("MaSettingsButton", () => {
  it("弹窗内应用后回传当前均线周期", async () => {
    const onChange = vi.fn();
    render(<MaSettingsButton value={[5, 10, 20]} onChange={onChange} />);
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: /均线设置/ }));
    expect(await screen.findByRole("dialog")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: /应\s*用/ }));
    expect(onChange).toHaveBeenCalledWith([5, 10, 20]);
  });

  it("周期越界时提示错误且不回传", async () => {
    const onChange = vi.fn();
    render(<MaSettingsButton value={[5, 400]} onChange={onChange} />);
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: /均线设置/ }));
    await screen.findByRole("dialog");
    await user.click(screen.getByRole("button", { name: /应\s*用/ }));

    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByText(/均线周期需为 1~250 的整数天/)).toBeTruthy();
  });
});
