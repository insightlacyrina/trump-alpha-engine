import type { HTMLAttributes, ReactNode } from 'react';
import { useDeepHoverHint } from '../hooks/useDeepHoverHint';
import './interactive.css';

type DeepHintProps = Omit<HTMLAttributes<HTMLDivElement>, 'onMouseEnter' | 'onMouseLeave'> & {
  text: ReactNode;
  hintClassName?: string;
};

export function DeepHint({ text, children, hintClassName = '', ...props }: DeepHintProps) {
  const { revealed, bind } = useDeepHoverHint();
  return (
    <div {...props} {...bind} data-hint-module>
      <div className={`deep-hint${revealed ? ' revealed' : ''} ${hintClassName}`.trim()} aria-hidden={!revealed}>
        {text}
      </div>
      {children}
    </div>
  );
}
