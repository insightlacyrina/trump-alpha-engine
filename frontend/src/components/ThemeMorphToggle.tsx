import React from 'react';

interface ThemeMorphToggleProps {
  theme: 'paper' | 'obsidian';
  onToggle: () => void;
}

/**
 * Apple Optical Area Equivalence Theme Morph Toggle:
 * - Warm Paper: 13px hollow circle ○ (inset 1.65px ring)
 * - Matte Obsidian: optically matched solid square ■ (scale 0.886, 90deg rotate)
 */
export const ThemeMorphToggle: React.FC<ThemeMorphToggleProps> = ({ theme, onToggle }) => {
  const isObsidian = theme === 'obsidian';
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-label="切换暖纸/墨黑主题"
      title="切换暖纸/墨黑主题"
      className="corner-tick-btn"
      style={{
        width: 30,
        height: 30,
        padding: 0,
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        background: 'transparent',
        border: 0,
        cursor: 'pointer'
      }}
    >
      <span
        style={{
          width: 13,
          height: 13,
          display: 'block',
          background: 'transparent',
          borderRadius: isObsidian ? '0px' : '50%',
          boxShadow: isObsidian
            ? 'inset 0 0 0 7px var(--ink)'
            : 'inset 0 0 0 1.65px var(--ink)',
          transform: isObsidian ? 'scale(0.886) rotate(90deg)' : 'scale(1) rotate(0deg)',
          transition:
            'border-radius 380ms cubic-bezier(0.34, 1.56, 0.64, 1), box-shadow 360ms cubic-bezier(0.22, 1, 0.36, 1), transform 380ms cubic-bezier(0.34, 1.56, 0.64, 1)'
        }}
      />
    </button>
  );
};
