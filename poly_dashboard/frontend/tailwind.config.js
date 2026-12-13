/** @type {import('tailwindcss').Config} */
export default {
  darkMode: 'class',
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      fontFamily: {
        sans: ['Inter', 'system-ui', '-apple-system', 'Segoe UI', 'sans-serif'],
        mono: ['JetBrains Mono', 'ui-monospace', 'SFMono-Regular', 'monospace'],
      },
      boxShadow: {
        'glass-dark': '0 10px 34px -10px rgba(2, 6, 23, 0.72), inset 0 1px 0 rgba(255, 255, 255, 0.06)',
        'glass-dark-hover': '0 14px 40px -10px rgba(37, 99, 235, 0.28), inset 0 1px 0 rgba(147, 197, 253, 0.14)',
        'glass-light': '0 6px 24px -8px rgba(15, 23, 42, 0.08), inset 0 1px 0 rgba(255, 255, 255, 0.9)',
        'glass-light-hover': '0 12px 30px -8px rgba(37, 99, 235, 0.14), inset 0 1px 0 rgba(255, 255, 255, 1)',
      },
    },
  },
  plugins: [],
}
