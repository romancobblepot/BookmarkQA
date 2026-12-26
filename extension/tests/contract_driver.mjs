// Driven by tests/test_extension_contract.py (not by `npm test`: the name does not end in .test.js).
// Runs the hosted mode with the real fetch against the real ingestion API and prints what happened, as JSON.
import { hostedPoster, hostedSyncOnce, readState } from "../src/hosted.js";

const settings = { server_url: process.env.API_URL, token: process.env.API_TOKEN, enabled: true, excluded_folders: [], excluded_sites: [], protocol: "hosted" };
const tree = (addresses) => [{ id: "0", title: "", children: [{ id: "1", title: "Bookmarks bar", children: [
  { title: "AI", children: addresses.map((address, n) => ({ title: `page ${n}`, url: address, dateAdded: 1_700_000_000_000 + n })) },
] }] }];
const box = { state: null };
const post = hostedPoster(settings);
const run = (addresses) => hostedSyncOnce({
  getTree: async () => tree(addresses), settings, post, load: async () => box.state, save: async (state) => { box.state = state; },
});

const five = Array.from({ length: 5 }, (_, n) => `https://page${n}.example/article`);
const odd = ["https://has space.example/", "https://user:pw@a.example/"]; // never sent
const results = [];
results.push(await run([...five, ...odd]));
results.push(await run([...five.slice(0, 3), "https://page9.example/new", ...odd])); // two removed, one added; 2 of 5 is not more than half
results.push(await run([...five.slice(0, 3), "https://page9.example/new", ...odd])); // nothing to do
console.log(JSON.stringify({ results, sent: readState(box.state).sent }));
