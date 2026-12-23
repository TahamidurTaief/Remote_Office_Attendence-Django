// A 12-character password from the browser's secure random source, with one of each kind of character.
window.ftPassword = function () {
  const kinds = ['ABCDEFGHJKLMNPQRSTUVWXYZ', 'abcdefghijkmnopqrstuvwxyz', '23456789', '!@#$%^&*'];
  const below = (max) => {
    const box = new Uint32Array(1), limit = Math.floor(2 ** 32 / max) * max;
    do { crypto.getRandomValues(box); } while (box[0] >= limit);
    return box[0] % max;
  };
  const pick = (text) => text[below(text.length)];
  const letters = kinds.map(pick);
  while (letters.length < 12) letters.push(pick(kinds.join('')));
  for (let i = letters.length - 1; i > 0; i--) {
    const j = below(i + 1);
    [letters[i], letters[j]] = [letters[j], letters[i]];
  }
  return letters.join('');
};
