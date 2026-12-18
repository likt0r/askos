// The Release tooling's configuration (ADR 0009, docs/releasing.md); release-it loads this file.
import fs from "node:fs";
import createPreset from "conventional-changelog-conventionalcommits";

// The next version comes from the commits: `fix` is the next PATCH, `feat` the next MINOR and a
// breaking change (`feat!`, a `BREAKING CHANGE:` footer) the next MAJOR, which the preset's own
// rule works out. Below 1.0.0 a breaking change is only the next MINOR: 1.0.0 is chosen with
// the Release button's `major` increment, once every target platform demonstrably works.
const preset = { name: "conventionalcommits" };
const { whatBump: presetWhatBump } = createPreset(preset);

function whatBump(commits) {
  const bump = presetWhatBump(commits); // null, or {level: 0 major, 1 minor, 2 patch}
  const version = fs.readFileSync("VERSION", "utf8").trim(); // the file the bumper writes
  if (bump && bump.level === 0 && Number(version.split(".")[0]) < 1) bump.level = 1;
  return bump;
}

export default {
  npm: false,
  git: {
    requireBranch: "main",
    requireCommits: true,
    commitMessage: "chore: release ${version}",
    tagName: "v${version}",
  },
  github: {
    release: true,
    draft: true,
  },
  plugins: {
    "@release-it/bumper": {
      in: "VERSION",
      out: "VERSION",
    },
    "@release-it/conventional-changelog": {
      preset,
      whatBump,
      infile: "CHANGELOG.md",
    },
  },
};
