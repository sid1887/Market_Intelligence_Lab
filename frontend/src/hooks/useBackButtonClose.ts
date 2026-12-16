"use client";

import { useLifoBackClose } from "./useOverlayNavigation";

/**
 * Intercepts Android hardware back button and mobile left-swipe back gestures
 * using LIFO overlay stack ordering so only the topmost open drawer closes.
 */
export function useBackButtonClose(
  isOpen: boolean,
  onClose: () => void,
  key: string,
  onForwardReopen?: () => void
) {
  useLifoBackClose(key, isOpen, onClose, onForwardReopen);
}
