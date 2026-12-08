import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { KeyRound, Pencil, PlugZap, Power, Trash2 } from "lucide-react";
import { type RowAction, RowActions } from "@/components/ui/row-actions";

describe("RowActions", () => {
  it("renders up to 3 visible actions inline with tone classes and hides hidden ones", async () => {
    const user = userEvent.setup();
    const onEdit = vi.fn();
    const onDel = vi.fn();
    const actions: RowAction[] = [
      { icon: PlugZap, label: "Test host", onClick: vi.fn(), tone: "accent" },
      { icon: Pencil, label: "Edit host", onClick: onEdit },
      { icon: Power, label: "Hidden action", onClick: vi.fn(), hidden: true },
      { icon: Trash2, label: "Delete host", onClick: onDel, tone: "danger" },
    ];

    render(<RowActions actions={actions} />);

    expect(screen.queryByRole("button", { name: "Hidden action" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "More actions" })).not.toBeInTheDocument();

    const testBtn = screen.getByRole("button", { name: "Test host" });
    const delBtn = screen.getByRole("button", { name: "Delete host" });
    expect(testBtn.className).toContain("hover:text-accent-fg");
    expect(delBtn.className).toContain("hover:text-down");

    await user.click(screen.getByRole("button", { name: "Edit host" }));
    expect(onEdit).toHaveBeenCalledTimes(1);
  });

  it("moves trailing actions into an overflow menu when 4 or more visible actions exist", async () => {
    const user = userEvent.setup();
    const onToken = vi.fn();
    const onDelete = vi.fn();
    const actions: RowAction[] = [
      { icon: PlugZap, label: "Test host", onClick: vi.fn() },
      { icon: KeyRound, label: "Generate token", onClick: onToken, tone: "accent" },
      { icon: Pencil, label: "Edit host", onClick: vi.fn() },
      { icon: Trash2, label: "Delete host", onClick: onDelete, tone: "danger" },
    ];

    render(<RowActions actions={actions} />);

    expect(screen.getByRole("button", { name: "Test host" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Generate token" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit host" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Delete host" })).not.toBeInTheDocument();

    const more = await screen.findByRole("button", { name: "More actions" });
    await user.click(more);

    const editItem = await screen.findByRole("menuitem", { name: "Edit host" });
    const delItem = await screen.findByRole("menuitem", { name: "Delete host" });
    expect(editItem).toBeInTheDocument();
    expect(delItem.className).toContain("text-down");

    await user.click(delItem);
    expect(onDelete).toHaveBeenCalledTimes(1);
  });
});
