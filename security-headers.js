'use strict';
/* Express middleware: security headers + CORS limits for easypdf.co.in
   npm install helmet cors
   In your server file, BEFORE routes and BEFORE express.static:
       const { securityHeaders, apiCors } = require('./security-headers');
       app.use(securityHeaders);
       app.use('/api', apiCors);                    // replaces app.use(cors()) */
const helmet = require('helmet');
const cors = require('cors');

const GOOGLE = [
  'https://pagead2.googlesyndication.com', 'https://*.googlesyndication.com', 'https://*.g.doubleclick.net',
  'https://partner.googleadservices.com', 'https://tpc.googlesyndication.com', 'https://adservice.google.com',
  'https://www.googletagmanager.com', 'https://www.google-analytics.com', 'https://*.google-analytics.com',
  'https://*.analytics.google.com', 'https://www.google.com', 'https://fundingchoicesmessages.google.com',
];

// Starts in REPORT-ONLY mode: nothing breaks, the browser console lists what would be blocked.
// After a week with no important warnings, change REPORT_ONLY to false.
const REPORT_ONLY = true;

const csp = helmet.contentSecurityPolicy({
  useDefaults: false,
  reportOnly: REPORT_ONLY,
  directives: {
    defaultSrc: ["'self'"],
    scriptSrc: ["'self'", "'unsafe-inline'", ...GOOGLE],      // inline scripts are used by your pages
    styleSrc: ["'self'", "'unsafe-inline'"],
    imgSrc: ["'self'", 'data:', 'blob:', 'https:'],
    fontSrc: ["'self'", 'data:'],
    connectSrc: ["'self'", ...GOOGLE],
    frameSrc: ["'self'", 'https://googleads.g.doubleclick.net', 'https://tpc.googlesyndication.com', 'https://www.google.com'],
    workerSrc: ["'self'", 'blob:'],                            // in-browser PDF tools
    objectSrc: ["'none'"],
    baseUri: ["'self'"],
    formAction: ["'self'"],
    frameAncestors: ["'none'"],
  },
});

const permissions = (_req, res, next) => {
  res.setHeader('Permissions-Policy', 'camera=(), microphone=(), geolocation=(), payment=(), usb=()');
  next();
};

const securityHeaders = [
  (_req, res, next) => { res.removeHeader('X-Powered-By'); next(); },
  helmet({
    contentSecurityPolicy: false,                                // set separately above
    strictTransportSecurity: { maxAge: 63072000, includeSubDomains: true },
    referrerPolicy: { policy: 'strict-origin-when-cross-origin' },
    frameguard: { action: 'deny' },
    crossOriginEmbedderPolicy: false,                            // keeps AdSense working
    crossOriginResourcePolicy: { policy: 'cross-origin' },       // keeps logo/images usable by others
  }),
  csp,
  permissions,
];

// Only your own pages may call your API from a browser (static pages can stay public).
const ALLOWED = ['https://easypdf.co.in', 'https://www.easypdf.co.in'];
const apiCors = cors({
  origin: (origin, cb) => cb(null, !origin || ALLOWED.includes(origin)),
  methods: ['GET', 'POST'],
  maxAge: 600,
});

module.exports = { securityHeaders, apiCors };
