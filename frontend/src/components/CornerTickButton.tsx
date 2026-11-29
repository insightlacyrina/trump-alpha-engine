import type { ButtonHTMLAttributes, Ref } from 'react';

interface CornerTickButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  active?: boolean;
  inputRef?: Ref<HTMLButtonElement>;
}

export function CornerTickButton({
  active, className = '', inputRef, children, ...rest
}: CornerTickButtonProps) {
  return <button ref={inputRef} type="button" aria-pressed={active}
    className={`corner-tick-btn ${active ? 'is-active' : ''} ${className}`.trim()} {...rest}>
    {children}
  </button>;
}
