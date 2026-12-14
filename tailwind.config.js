module.exports = {
  content: [
    './templates/**/*.html',
    './static/js/**/*.js',
  ],
  theme: {
    extend: {
      fontFamily: {
        sans: ["'IBM Plex Sans Arabic'", "'Readex Pro'", 'system-ui', 'sans-serif'],
      },
      colors: {
        bg: '#fcfbfa',
        panel: '#ffffff',
        line: '#efebe7',
        soft: '#f6f2ee',
        ink: '#1d1b19',
        muted: '#7a736c',
        faint: '#a9a29b',
        brand: {
          DEFAULT: '#ee6b2d',
          hover: '#d95b20',
          soft: '#fdeee6',
          ink: '#b8481a',
        },
        vgreen: { DEFAULT: '#1f9d55', soft: '#e6f6ec' },
        vamber: { DEFAULT: '#d98a07', soft: '#fdf3dc' },
        vred: { DEFAULT: '#d6453d', soft: '#fbe9e8' },
        vblue: { DEFAULT: '#2f6fde', soft: '#e8effc' },
      },
      borderRadius: {
        card: '14px',
      },
    },
  },
  plugins: [],
};
