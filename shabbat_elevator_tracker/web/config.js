// Default API base for this web client. Empty = the server that serves this page.
// When hosting the static files elsewhere, set e.g. "https://elevator.example.com", or null for
// no default server: the page then asks where the times come from (tools/build_site.py does).
export const DEFAULT_API_BASE = "";
// A test build beside the main site, on the same origin ("dev": tools/build_site.py --channel dev).
// Its storage is kept apart, so testing it never touches the main site's phone setup.
export const CHANNEL = "";
// The version of these files; empty = the same as the server's (it serves both).
export const VERSION = "";
// The build of these files, compared with version.json beside them (update.js); empty = no such file.
export const BUILD = "";
