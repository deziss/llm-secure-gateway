import DOMPurify from "dompurify";
import hljs from "highlight.js/lib/common";
import "highlight.js/styles/github-dark.css";
import { Marked } from "marked";
import { type MouseEvent, useMemo } from "react";
import { toast } from "sonner";
import { cn } from "@/lib/cn";

/**
 * Model output is untrusted. Every string becomes HTML only through
 * renderMarkdownHtml, which runs DOMPurify on the marked output. Code is
 * escaped (or highlighted by highlight.js, which escapes too) before it is
 * wrapped in markup.
 */

const escapeHtml = (s: string) =>
  s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

const MD_FENCE = /^(`{3,}|~{3,})[ \t]*(?:markdown|md)[ \t]*$/i;

/** Models often wrap a whole answer in a ```markdown fence; show it rendered instead. */
export function unwrapMarkdownFences(text: string): string {
  const lines = text.replace(/\r\n/g, "\n").trim().split("\n");
  const open = lines.length > 1 ? (lines[0] ?? "").match(MD_FENCE) : null;
  if (open && (lines[lines.length - 1] ?? "").trim() === open[1])
    return lines.slice(1, -1).join("\n");
  return text.replace(
    /^(`{3,}|~{3,})[ \t]*(?:markdown|md)[ \t]*\n((?:(?!^(?:`{3}|~{3}))[\s\S])*?)^\1[ \t]*$/gim,
    "$2",
  );
}

const md = new Marked({
  gfm: true,
  breaks: true,
  renderer: {
    code({ text, lang }) {
      const name = (lang ?? "").trim().split(/\s+/)[0] ?? "";
      const known = name && hljs.getLanguage(name) ? name : "";
      let html: string;
      if (known) html = hljs.highlight(text, { language: known, ignoreIllegals: true }).value;
      else if (text.length < 20_000) html = hljs.highlightAuto(text).value;
      else html = escapeHtml(text);
      const label = known || escapeHtml(name) || "code";
      return (
        `<div class="md-code"><div class="md-code-bar"><span>${label}</span>` +
        `<button type="button" data-copy-code aria-label="Copy code">Copy</button></div>` +
        `<pre><code class="hljs">${html}</code></pre></div>`
      );
    },
  },
});

let hooksInstalled = false;
function installHooks() {
  if (hooksInstalled) return;
  hooksInstalled = true;
  // Links leave the app in a new tab without leaking the referrer or opener.
  DOMPurify.addHook("afterSanitizeAttributes", (node) => {
    if (node.tagName !== "A") return;
    const href = node.getAttribute("href") ?? "";
    if (/^(https?:|mailto:)/i.test(href)) {
      node.setAttribute("target", "_blank");
      node.setAttribute("rel", "noopener noreferrer nofollow");
    }
  });
}

/** Markdown to sanitized HTML. Exported for tests. */
export function renderMarkdownHtml(text: string): string {
  installHooks();
  const raw = md.parse(unwrapMarkdownFences(text), { async: false }) as string;
  return DOMPurify.sanitize(raw, {
    FORBID_TAGS: ["style", "form", "input", "textarea", "select", "iframe", "object", "embed"],
  });
}

/** Rendered Markdown. Copy-code buttons are handled by delegation on the wrapper. */
export function Markdown({ text, className }: { text: string; className?: string }) {
  const html = useMemo(() => renderMarkdownHtml(text), [text]);
  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: the copy buttons inside are the controls; this wrapper only delegates their clicks
    // biome-ignore lint/a11y/useKeyWithClickEvents: keyboard activation of those buttons fires a click that bubbles here
    <div
      className={cn(
        "md-body min-w-0 break-words text-sm leading-relaxed text-ink",
        "[&_p]:my-2 [&_p:first-child]:mt-0 [&_p:last-child]:mb-0",
        "[&_h1]:mt-4 [&_h1]:mb-2 [&_h1]:text-[1rem] [&_h1]:leading-6 [&_h1]:font-bold [&_h1]:text-ink [&_h2]:mt-3 [&_h2]:mb-2 [&_h2]:font-bold [&_h3]:mt-3 [&_h3]:mb-1 [&_h3]:font-semibold",
        "[&_ul]:my-2 [&_ul]:list-disc [&_ul]:pl-5 [&_ol]:my-2 [&_ol]:list-decimal [&_ol]:pl-5",
        "[&_a]:text-accent-fg [&_a]:underline [&_a]:underline-offset-2",
        "[&_blockquote]:border-l-2 [&_blockquote]:border-hairline [&_blockquote]:pl-3 [&_blockquote]:text-ink-muted",
        "[&_table]:my-2 [&_table]:block [&_table]:overflow-x-auto [&_td]:border [&_td]:border-hairline [&_td]:px-2 [&_td]:py-1 [&_th]:border [&_th]:border-hairline [&_th]:px-2 [&_th]:py-1",
        "[&_:not(pre)>code]:rounded-control [&_:not(pre)>code]:bg-inset [&_:not(pre)>code]:px-1 [&_:not(pre)>code]:py-0.5 [&_:not(pre)>code]:font-mono [&_:not(pre)>code]:text-[0.85em]",
        "[&_.md-code]:my-2 [&_.md-code]:overflow-hidden [&_.md-code]:rounded-control [&_.md-code]:border [&_.md-code]:border-hairline",
        "[&_.md-code-bar]:flex [&_.md-code-bar]:items-center [&_.md-code-bar]:justify-between [&_.md-code-bar]:bg-inset [&_.md-code-bar]:px-3 [&_.md-code-bar]:py-1 [&_.md-code-bar]:text-micro [&_.md-code-bar]:text-ink-muted",
        "[&_.md-code-bar_button]:font-medium [&_.md-code-bar_button]:text-ink-muted [&_.md-code-bar_button:hover]:text-ink",
        "[&_pre]:m-0 [&_pre]:overflow-x-auto [&_pre]:bg-[#0d1117] [&_pre]:p-3 [&_pre]:font-mono [&_pre]:text-xs [&_pre]:text-[#c9d1d9]",
        className,
      )}
      onClick={copyCodeBlock}
      // Sanitized by DOMPurify in renderMarkdownHtml; see the note at the top of this file.
      // biome-ignore lint/security/noDangerouslySetInnerHtml: output is sanitized
      dangerouslySetInnerHTML={{ __html: html }}
    />
  );
}

function copyCodeBlock(e: MouseEvent<HTMLDivElement>) {
  const btn = (e.target as Element).closest("[data-copy-code]");
  if (!btn) return;
  const pre = btn.closest(".md-code")?.querySelector("pre");
  if (!pre) return;
  navigator.clipboard
    .writeText(pre.textContent ?? "")
    .then(() => toast.success("Code copied"))
    .catch(() => toast.error("Copy failed. Select the code and copy it by hand."));
}
