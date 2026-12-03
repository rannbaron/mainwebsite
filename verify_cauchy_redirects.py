#!/usr/bin/env python3
"""Verifies HTTP redirect behavior on sites.math.duke.edu/~rann/ and services.math.duke.edu/~rann/."""

import requests

REDIRECT_TESTS = [
    ("https://sites.math.duke.edu/~rann/", "https://rannbar-on.com/duke/"),
    ("https://sites.math.duke.edu/~rann/project/106lmaterials/", "https://rannbar-on.com/duke/project/106lmaterials/"),
    ("https://sites.math.duke.edu/~rann/project/106Lmaterials/", "https://rannbar-on.com/duke/project/106lmaterials/"),
    ("https://sites.math.duke.edu/~rann/project/105lmaterials/", "https://rannbar-on.com/duke/project/105lmaterials/"),
    ("https://sites.math.duke.edu/~rann/106Lmaterials/info.pdf", "https://rannbar-on.com/duke/106Lmaterials/info.pdf"),
    ("https://sites.math.duke.edu/~rann/cv.pdf", "https://rannbar-on.com/duke/cv.pdf"),
]

NO_REDIRECT_TESTS = [
    "https://sites.math.duke.edu/~rann/status.html",
    "https://sites.math.duke.edu/~rann/status.json",
    "https://sites.math.duke.edu/~rann/ncga_status.json",
    "https://sites.math.duke.edu/~rann/interactive_map.html",
]


def main():
    all_ok = True
    print("=== SHOULD REDIRECT (301 -> rannbar-on.com/duke/...) ===")
    for url, expected in REDIRECT_TESTS:
        r = requests.head(url, allow_redirects=False, timeout=15)
        loc = r.headers.get("Location", "")
        ok = (r.status_code == 301 and loc == expected)
        all_ok = all_ok and ok
        print(f"  [{'PASS' if ok else 'FAIL'}] {url} -> HTTP {r.status_code} | Location: {loc}")

    print("\n=== SHOULD NOT REDIRECT (200 OK on sites.math.duke.edu) ===")
    for url in NO_REDIRECT_TESTS:
        r = requests.head(url, allow_redirects=False, timeout=15)
        ok = (r.status_code == 200 and "Location" not in r.headers)
        all_ok = all_ok and ok
        print(f"  [{'PASS' if ok else 'FAIL'}] {url} -> HTTP {r.status_code} | Location: {r.headers.get('Location', '(none)')}")

    print("\n=== services.math.duke.edu -> sites.math.duke.edu -> rannbar-on.com/duke/ ===")
    r = requests.get("https://services.math.duke.edu/~rann/project/106lmaterials/", allow_redirects=True, timeout=15)
    chain = [f"{h.status_code}->{h.headers.get('Location')}" for h in r.history]
    ok = (r.status_code == 200 and r.url == "https://rannbar-on.com/duke/project/106lmaterials/")
    all_ok = all_ok and ok
    print(f"  [{'PASS' if ok else 'FAIL'}] Final: {r.status_code} {r.url} | Chain: {chain}")

    if not all_ok:
        raise SystemExit(1)
    print("\nALL CHECKS PASSED!")


if __name__ == "__main__":
    main()
