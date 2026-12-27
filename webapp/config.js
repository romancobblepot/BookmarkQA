// Fixed settings of the web app (11.164). None of these is a secret: the app client is a public single-page client (no secret), and every
// request still needs the signed-in user's token.
export const API_BASE = "https://api.bookmarkqa.com";
export const COGNITO_DOMAIN = "https://us-east-1qq6e2ugns.auth.us-east-1.amazoncognito.com";
export const CLIENT_ID = "560q8sd1sg7kjbv37ko8tufpju";
export const SCOPE = "openid email";
/** The sign-in return address and the sign-out address for a page address (11.283): the page's own origin, so the same files work on this Mac
 *  (http://localhost:3000) and on the public site (https://www.bookmarkqa.com). Both must be registered in Cognito's app client. */
export const addressesFor = (origin) => ({ redirect: `${origin}/callback`, signOut: `${origin}/` });
const HERE = addressesFor(globalThis.location?.origin ?? "http://localhost:3000");  // no page (the node tests): the local address
export const REDIRECT_URI = HERE.redirect;  // registered in Cognito as a callback address
export const SIGN_OUT_URI = HERE.signOut;   // registered in Cognito as a sign-out address (11.191)
export const MAX_MESSAGE_CHARS = 2000;                         // the server's limit (docs/chat_client.md)
export const TOKEN_MARGIN_MS = 30_000;                         // sign in again this long before the token ends
