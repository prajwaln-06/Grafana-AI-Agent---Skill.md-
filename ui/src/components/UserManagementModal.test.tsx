import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { UserManagementModal } from "./UserManagementModal";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("shows an unavailable queue until a successful retry confirms it is empty", async () => {
  let failed = true;
  vi.spyOn(console, "error").mockImplementation(() => {});
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path.endsWith("/pending-deletions")) {
      return failed ? new Response("", { status: 503 }) : Response.json({ pending_deletions: [] });
    }
    return Response.json({ users: [], folders: [] });
  }));

  render(<UserManagementModal isOpen onClose={() => {}} initialTab="pending_deletions" />);
  expect((await screen.findByRole("alert")).textContent).toContain("Could not load");
  expect(screen.queryByText("No Pending Deletions")).toBeNull();
  expect(screen.queryByText(/Total: 0 pending/)).toBeNull();
  failed = false;
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("No Pending Deletions")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
});
