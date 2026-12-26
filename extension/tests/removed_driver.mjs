// Driven by tests/test_e2e_files.py (not by `npm test`: the name does not end in .test.js).
// One hosted check of the real extension code (src/hosted.js) against the real ingestion API and query service, with the browser's bookmarks, the saved memory and the
// "retry" button given by the environment. The memory is printed so the next run can start from it. (11.202)
import { hostedPager, hostedPoster, hostedSyncOnce } from "../src/hosted.js";

const settings = { server_url: process.env.API_URL, token: process.env.API_TOKEN, enabled: true, excluded_folders: [], excluded_sites: [], protocol: "hosted" };
const addresses = JSON.parse(process.env.BOOKMARKS);
const tree = [{ id: "0", title: "", children: [{ id: "1", title: "Bookmarks bar", children: addresses.map((address, n) => ({ title: `page ${n}`, url: address })) }] }];
const box = { state: process.env.STATE ? JSON.parse(process.env.STATE) : null, calls: [] };
const poster = hostedPoster(settings);
const result = await hostedSyncOnce({
  getTree: async () => tree, settings, clock: () => Number(process.env.NOW || Date.now()),
  post: async (path, body) => { box.calls.push([path, body.bookmarks?.map((b) => b.url) ?? body.urls]); return poster(path, body); },
  getPages: hostedPager(settings),
  takeRetry: async () => process.env.RETRY === "1",
  load: async () => box.state, save: async (state) => { box.state = state; },
});
console.log(JSON.stringify({ result, calls: box.calls, state: box.state }));
