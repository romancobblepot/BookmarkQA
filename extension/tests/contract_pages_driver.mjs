// Driven by tests/test_pages_route.py (not by `npm test`: the name does not end in .test.js).
// Runs one hosted check with the real fetch against the real query service's GET /pages; the sending itself is only recorded.
import { hostedPager, hostedSyncOnce } from "../src/hosted.js";

const settings = { server_url: process.env.API_URL, token: process.env.API_TOKEN, enabled: true, excluded_folders: [], excluded_sites: [], protocol: "hosted" };
const addresses = ["https://news.example/a?utm_source=mail&id=7", "https://docs.example/guide", "https://only-here.example/new"];
const tree = [{ id: "0", title: "", children: [{ id: "1", title: "Bookmarks bar", children: addresses.map((address, n) => ({ title: `page ${n}`, url: address })) }] }];
const box = { state: null, calls: [] };
const result = await hostedSyncOnce({
  getTree: async () => tree, settings,
  post: async (path, body) => { box.calls.push([path, body.bookmarks?.map((b) => b.url) ?? body.urls]); return {}; },
  getPages: hostedPager(settings),
  load: async () => box.state, save: async (state) => { box.state = state; },
});
console.log(JSON.stringify({ result, calls: box.calls, held: box.state.held, sent: box.state.sent }));
