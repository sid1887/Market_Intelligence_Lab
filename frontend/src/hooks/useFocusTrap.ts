"use client";

import { useRef } from "react";
import { useAccessibleFocusTrap } from "./useOverlayNavigation";

/**
 * Accessible focus trap inside modal dialogs and slide-over drawers.
 * Delegates to useAccessibleFocusTrap (non-stealing escapeRef & getClientRects fixed-pos check).
 */
export function useFocusTrap<T extends HTMLElement = HTMLDivElement>(
  isActive: boolean,
  onEscape?: () => void
) {
  const containerRef = useRef<T | null>(null);
  useAccessibleFocusTrap(containerRef, isActive, () => {
    if (onEscape) onEscape();
  });
  return containerRef;
}

export default useFocusTrap;
