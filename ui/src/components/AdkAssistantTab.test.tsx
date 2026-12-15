import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { adkChat } from "../api";
import AdkAssistantTab from "./AdkAssistantTab";

vi.mock("../api", () => ({
  adkChat: vi.fn(async () => ({ sessionId: "first-session", answer: "First reply", steps: [] })),
  fetchAdkBoard: vi.fn(async () => ({ panels: [] })),
}));

afterEach(() => {
  cleanup();
  delete (HTMLElement.prototype as Partial<HTMLElement>).scrollIntoView;
});

it("starts with a fresh transcript and session when the account changes", async () => {
  HTMLElement.prototype.scrollIntoView = vi.fn();
  const { rerender } = render(<AdkAssistantTab key="first" externalPrompt="Private question" />);
  await screen.findByText("First reply");
  rerender(<AdkAssistantTab key="second" externalPrompt="New question" />);
  await waitFor(() => expect(adkChat).toHaveBeenLastCalledWith("New question", null));
  expect(screen.queryByText("Private question")).toBeNull();
});
