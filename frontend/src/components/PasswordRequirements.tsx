"use client";

import { useLanguage } from "@/context/LanguageContext";

export default function PasswordRequirements({ value }: { value: string }) {
  const { t } = useLanguage();
  const pwd = (value ?? "").trim();

  const rules = [
    { key: "password_req_min_length", met: Array.from(pwd).length >= 8 },
    { key: "password_req_uppercase", met: /\p{Lu}/u.test(pwd) },
    { key: "password_req_lowercase", met: /\p{Ll}/u.test(pwd) },
    { key: "password_req_number", met: /\p{Nd}/u.test(pwd) },
    // Must stay in sync with SPECIAL_PASSWORD_CHARS in backend/app/auth.py.
    { key: "password_req_special", met: /[!@#$%&*_+?-]/.test(pwd) },
  ];

  return (
    <ul className="mt-3 space-y-1.5">
      {rules.map((rule) => (
        <li
          key={rule.key}
          className={`flex items-center gap-2 text-xs font-bold ${rule.met ? "text-green-600" : "text-red-500"}`}
        >
          <span aria-hidden="true" className="inline-flex h-4 w-4 items-center justify-center">
            {rule.met ? "✓" : "•"}
          </span>
          <span>{t(rule.key)}</span>
        </li>
      ))}
    </ul>
  );
}
