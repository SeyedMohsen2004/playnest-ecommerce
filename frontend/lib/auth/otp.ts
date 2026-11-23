const ASCII_ZERO = 0x30;
const PERSIAN_ZERO = 0x06f0;
const ARABIC_INDIC_ZERO = 0x0660;
const OTP_LENGTH = 6;

function toAsciiDigit(digit: string, zeroCodePoint: number) {
  return String.fromCharCode(
    ASCII_ZERO + digit.charCodeAt(0) - zeroCodePoint,
  );
}

export function normalizeOtpDigits(value: string) {
  return value
    .replace(/[\u06F0-\u06F9]/g, (digit) =>
      toAsciiDigit(digit, PERSIAN_ZERO),
    )
    .replace(/[\u0660-\u0669]/g, (digit) =>
      toAsciiDigit(digit, ARABIC_INDIC_ZERO),
    )
    .replace(/\D/g, "")
    .slice(0, OTP_LENGTH);
}
