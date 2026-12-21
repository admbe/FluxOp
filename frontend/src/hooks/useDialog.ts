import { useEffect, useRef, type RefObject } from "react";

/**
 * Keyboard behaviour every modal dialog, drawer and side panel shares
 * (MVP usability keyboard pass):
 *
 * - focus moves into the dialog when it opens ([autofocus] / [data-autofocus]
 *   first, then the first focusable control, then the container itself);
 * - Tab and Shift+Tab cycle inside the dialog (focus trap);
 * - Escape closes the topmost open dialog only, so a confirm dialog opened
 *   from another modal does not close both;
 * - focus returns to the control that opened the dialog when it closes.
 *
 * Attach the returned ref to the dialog's panel element and give that element
 * `tabIndex={-1}` so it can receive focus when it has no controls.
 */

const FOCUSABLE = [
  "a[href]",
  "button:not([disabled])",
  "input:not([disabled]):not([type='hidden'])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  "summary",
  "[tabindex]:not([tabindex='-1'])",
].join(",");

// Open dialogs, innermost last. Only the innermost one reacts to keys.
const stack: HTMLElement[] = [];

function focusable(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
    (element) => element.getAttribute("aria-hidden") !== "true" && element.offsetParent !== null,
  );
}

export function useDialogFocus<T extends HTMLElement = HTMLDivElement>(
  onClose: () => void,
  options: { active?: boolean } = {},
): RefObject<T | null> {
  const { active = true } = options;
  const ref = useRef<T>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    if (!active) return;
    const container = ref.current;
    if (!container) return;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    stack.push(container);

    if (!container.contains(document.activeElement)) {
      const preferred = container.querySelector<HTMLElement>("[autofocus], [data-autofocus]");
      const target = preferred && !(preferred as HTMLButtonElement).disabled
        ? preferred
        : focusable(container)[0] ?? container;
      target.focus({ preventScroll: true });
    }

    const onKey = (event: KeyboardEvent) => {
      if (stack[stack.length - 1] !== container) return;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const items = focusable(container);
      if (!items.length) {
        event.preventDefault();
        container.focus();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      const current = document.activeElement;
      const outside = !container.contains(current);
      if (event.shiftKey && (current === first || outside)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (current === last || outside)) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKey, true);
    return () => {
      document.removeEventListener("keydown", onKey, true);
      const index = stack.lastIndexOf(container);
      if (index !== -1) stack.splice(index, 1);
      if (previous && previous.isConnected) previous.focus({ preventScroll: true });
    };
  }, [active]);

  return ref;
}
