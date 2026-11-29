import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import type { CSSProperties, KeyboardEvent, ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { CornerTickButton } from './CornerTickButton';
import '../interactive/interactive.css';

interface SafeAreaSubmenuProps {
  triggerLabel: string;
  triggerContent?: ReactNode;
  className?: string;
  children: ReactNode;
}

const actionSelector = 'button:not(:disabled), a[href], [role="menuitem"]:not([aria-disabled="true"])';

export function SafeAreaSubmenu({ triggerLabel, triggerContent, className = '', children }: SafeAreaSubmenuProps) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const overlay = useRef<HTMLDivElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const [bridge, setBridge] = useState<CSSProperties>();
  const pinned = useRef(false);
  const pointerY = useRef(0);
  const focusOnOpen = useRef(false);

  function dismiss(restoreFocus = false) {
    pinned.current = false;
    focusOnOpen.current = false;
    setOpen(false);
    if (restoreFocus) trigger.current?.focus({ preventScroll: true });
  }

  function remainsInMenu(target: EventTarget | null) {
    return target instanceof Node && (trigger.current?.contains(target) || overlay.current?.contains(target));
  }

  function layout() {
    const anchor = trigger.current?.getBoundingClientRect();
    const popup = menu.current;
    if (!anchor || !popup) return;

    const margin = 8;
    const gap = 6;
    const width = popup.offsetWidth;
    const height = popup.offsetHeight;
    const openRight = anchor.right + gap + width <= window.innerWidth - margin;
    const available = window.innerWidth - width - margin;
    const left = Math.max(margin, Math.min(available, openRight ? anchor.right + gap : anchor.left - gap - width));
    const top = Math.min(anchor.top, Math.max(margin, window.innerHeight - height - margin));
    popup.style.left = `${left}px`;
    popup.style.top = `${top}px`;
    popup.style.visibility = 'visible';

    const edge = openRight ? left : left + width;
    const originX = openRight ? anchor.right - 1 : anchor.left + 1;
    const originY = Math.max(anchor.top, Math.min(anchor.bottom, pointerY.current));
    const bridgeWidth = Math.abs(edge - originX);
    const bridgeTop = Math.min(top, originY);
    const bridgeHeight = Math.max(top + height, originY) - bridgeTop;
    const originPercent = ((originY - bridgeTop) / bridgeHeight) * 100;
    if (bridgeWidth < 1 || !Number.isFinite(originPercent)) {
      setBridge(undefined);
      return;
    }
    setBridge({
      top: bridgeTop,
      left: Math.min(edge, originX),
      width: bridgeWidth,
      height: bridgeHeight,
      clipPath: openRight
        ? `polygon(0 ${originPercent}%, 100% 0, 100% 100%)`
        : `polygon(100% ${originPercent}%, 0 0, 0 100%)`,
    });
  }

  useLayoutEffect(() => {
    if (!open) return;
    layout();
    if (focusOnOpen.current) {
      focusOnOpen.current = false;
      menu.current?.querySelector<HTMLElement>(actionSelector)?.focus();
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => {
      if (!remainsInMenu(event.target)) dismiss();
    };
    const scroll = (event: Event) => {
      if (!(event.target instanceof Node) || !menu.current?.contains(event.target)) dismiss();
    };
    document.addEventListener('pointerdown', outside, true);
    window.addEventListener('scroll', scroll, true);
    window.addEventListener('resize', layout);
    return () => {
      document.removeEventListener('pointerdown', outside, true);
      window.removeEventListener('scroll', scroll, true);
      window.removeEventListener('resize', layout);
    };
  }, [open]);

  function handleMenuKey(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      event.stopPropagation();
      event.preventDefault();
      dismiss(true);
      return;
    }
    const items = Array.from(menu.current?.querySelectorAll<HTMLElement>(actionSelector) ?? []);
    if (!items.length || !['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
    const index = items.indexOf(document.activeElement as HTMLElement);
    let next = index + 1;
    if (event.key === 'ArrowUp') next = index < 0 ? items.length - 1 : index - 1;
    if (event.key === 'Home') next = 0;
    if (event.key === 'End') next = items.length - 1;
    items[(next + items.length) % items.length].focus();
    event.preventDefault();
  }

  return (
    <>
      <CornerTickButton
        inputRef={trigger}
        className={className}
        aria-label={triggerLabel}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        onPointerEnter={(event) => {
          if (event.pointerType !== 'mouse' || pinned.current) return;
          pointerY.current = event.clientY;
          setOpen(true);
        }}
        onPointerMove={(event) => {
          pointerY.current = event.clientY;
          if (open) layout();
        }}
        onPointerLeave={(event) => {
          if (!pinned.current && !remainsInMenu(event.relatedTarget)) dismiss();
        }}
        onClick={(event) => {
          if (pinned.current) {
            dismiss();
            return;
          }
          pinned.current = true;
          if (event.detail === 0) {
            focusOnOpen.current = true;
            if (open) {
              focusOnOpen.current = false;
              menu.current?.querySelector<HTMLElement>(actionSelector)?.focus();
            }
          }
          setOpen(true);
        }}
        onKeyDown={(event) => {
          if (event.key === 'ArrowDown') {
            event.preventDefault();
            if (open) menu.current?.querySelector<HTMLElement>(actionSelector)?.focus();
            else event.currentTarget.click();
          } else if (event.key === 'Escape' && open) {
            event.preventDefault();
            event.stopPropagation();
            dismiss(true);
          }
        }}
      >
        {triggerContent ?? triggerLabel}
      </CornerTickButton>
      {open && createPortal(
        <div
          className="safe-menu-overlay"
          ref={overlay}
          onPointerLeave={(event) => {
            if (!pinned.current && !remainsInMenu(event.relatedTarget)) dismiss();
          }}
          onBlur={(event) => {
            if (!remainsInMenu(event.relatedTarget)) dismiss();
          }}
        >
          {bridge && <div className="safe-menu-bridge" aria-hidden="true" style={bridge} />}
          <div
            className="safe-menu"
            id={id}
            ref={menu}
            role="menu"
            aria-label={triggerLabel}
            onKeyDown={handleMenuKey}
            onClickCapture={(event) => {
              if (event.target instanceof Element && event.target.closest(actionSelector)) {
                trigger.current?.focus({ preventScroll: true });
              }
            }}
            onClick={(event) => {
              if (event.target instanceof Element && event.target.closest(actionSelector)) dismiss();
            }}
          >
            {children}
          </div>
        </div>,
        document.body,
      )}
    </>
  );
}
