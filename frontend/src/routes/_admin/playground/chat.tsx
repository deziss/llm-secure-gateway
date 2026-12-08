import { createFileRoute } from "@tanstack/react-router";
import { ChatPage } from "@/features/playground/chat/chat-page";

export const Route = createFileRoute("/_admin/playground/chat")({
  component: ChatPage,
});
