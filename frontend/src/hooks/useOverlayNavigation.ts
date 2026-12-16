import { useEffect, useRef } from "react";

const MODAL_STACK: string[] = [];

export function useLifoBackClose(
  drawerKey: string,
  isOpen: boolean,
  onClose: () => void,
  onForwardReopen?: () => void
): void {
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const onForwardReopenRef = useRef(onForwardReopen);
  onForwardReopenRef.current = onForwardReopen;
  const openedByPopRef = useRef(false);

  useEffect(() => {
    if (!isOpen) {
      if (!onForwardReopenRef.current) return;
      const handleForwardPop = (e: PopStateEvent) => {
        if (e.state && e.state.milOverlayKey === drawerKey) {
          openedByPopRef.current = true;
          onForwardReopenRef.current?.();
        }
      };
      window.addEventListener("popstate", handleForwardPop);
      return () => window.removeEventListener("popstate", handleForwardPop);
    }

    MODAL_STACK.push(drawerKey);
    if (openedByPopRef.current) {
      openedByPopRef.current = false;
    } else {
      window.history.pushState({ milOverlayKey: drawerKey }, "");
    }

    const handlePop = () => {
      const top = MODAL_STACK[MODAL_STACK.length - 1];
      if (top === drawerKey) {
        MODAL_STACK.pop();
        onCloseRef.current();
      }
    };
    window.addEventListener("popstate", handlePop);
    return () => {
      window.removeEventListener("popstate", handlePop);
      const idx = MODAL_STACK.lastIndexOf(drawerKey);
      if (idx !== -1) MODAL_STACK.splice(idx, 1);
    };
  }, [drawerKey, isOpen]);
}

export function useAccessibleFocusTrap(
  containerRef: React.RefObject<HTMLElement | null>,
  isOpen: boolean,
  onEscape: () => void
): void {
  const escapeRef = useRef(onEscape);
  escapeRef.current = onEscape;

  useEffect(() => {
    if (!isOpen) return;
    const prevFocused = document.activeElement as HTMLElement | null;
    const node = containerRef.current;
    if (!node) return;

    const getFocusables = (): HTMLElement[] =>
      Array.from(
        node.querySelectorAll<HTMLElement>(
          'a[href], button:not([disabled]), textarea:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])'
        )
      ).filter((el) => {
        const style = window.getComputedStyle(el);
        return style.display !== "none" && style.visibility !== "hidden" && el.getClientRects().length > 0;
      });

    const focusables = getFocusables();
    const timer = window.setTimeout(() => {
      if (focusables[0]) focusables[0].focus({ preventScroll: true });
      else node.focus({ preventScroll: true });
    }, 30);

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        escapeRef.current();
        return;
      }
      if (e.key !== "Tab") return;
      const items = getFocusables();
      if (items.length === 0) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };

    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("keydown", onKeyDown, true);
      prevFocused?.focus?.({ preventScroll: true });
    };
  }, [containerRef, isOpen]);
}
