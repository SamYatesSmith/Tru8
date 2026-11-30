import type { CSSProperties, ReactNode } from 'react';

interface ScrollRevealProps {
  children: ReactNode;
  delay?: number;
  className?: string;
  as?: 'div' | 'section' | 'article';
}

/**
 * Wraps children with a CSS opacity + 12px translateY fade-in that starts on
 * page load. Server component — no JS required, content ships visible in HTML
 * and becomes fully visible after 600ms. prefers-reduced-motion suppresses
 * the animation entirely. The delay prop staggers sequential reveals.
 */
export function ScrollReveal({
  children,
  delay = 0,
  className = '',
  as: Tag = 'div',
}: ScrollRevealProps) {
  const style: CSSProperties | undefined = delay > 0 ? { animationDelay: `${delay}ms` } : undefined;
  return (
    <Tag className={`scroll-reveal${className ? ` ${className}` : ''}`} style={style}>
      {children}
    </Tag>
  );
}
