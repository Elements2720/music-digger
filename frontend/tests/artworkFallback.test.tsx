import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { Artwork, localTrackArtworkUrl } from "../src/components/ui";

afterEach(cleanup);

describe("Artwork remote-to-local fallback", () => {
  it("renders remote artwork URL normally", () => {
    const { container } = render(
      <Artwork
        track={{
          id: "itunes:1",
          title: "Horizon",
          artist: "ARTBAT",
          artwork_url: "https://cdn.test/horizon.jpg",
          has_local_file: true,
        }}
      />,
    );
    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    expect(img?.getAttribute("src")).toBe("https://cdn.test/horizon.jpg");
  });

  it("falls back once from failed remote artwork to local artwork endpoint, then to initials", () => {
    const { container } = render(
      <Artwork
        track={{
          id: "local:abc 1",
          title: "Fly Away",
          artist: "Ahmet Kilic",
          artwork_url: "https://cdn.test/dead.jpg",
          has_local_file: true,
        }}
      />,
    );
    const remoteImg = container.querySelector("img");
    expect(remoteImg?.getAttribute("src")).toBe("https://cdn.test/dead.jpg");

    fireEvent.error(remoteImg!);
    const localImg = container.querySelector("img");
    expect(localImg).not.toBeNull();
    expect(localImg?.getAttribute("src")).toBe(
      "/api/catalog/tracks/local%3Aabc%201/artwork",
    );

    fireEvent.error(localImg!);
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText("AK")).toBeTruthy();
  });

  it("matches Python quote(safe='') escaping for ! ' ( ) * so duplicate guard holds", () => {
    const trackId = "local:a!b'c(d)*e";
    const expectedUrl = "/api/catalog/tracks/local%3Aa%21b%27c%28d%29%2Ae/artwork";
    expect(localTrackArtworkUrl(trackId)).toBe(expectedUrl);

    const { container } = render(
      <Artwork
        track={{
          id: trackId,
          title: "Special",
          artist: "Ahmet Kilic",
          artwork_url: expectedUrl,
          has_local_file: true,
        }}
      />,
    );
    const img = container.querySelector("img");
    expect(img?.getAttribute("src")).toBe(expectedUrl);

    fireEvent.error(img!);
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText("AK")).toBeTruthy();
  });

  it("falls directly to initials when non-local track remote artwork fails", () => {
    const { container } = render(
      <Artwork
        track={{
          id: "itunes:99",
          title: "Track",
          artist: "Ahmet Kilic",
          artwork_url: "https://cdn.test/dead.jpg",
          has_local_file: false,
        }}
      />,
    );
    fireEvent.error(container.querySelector("img")!);
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText("AK")).toBeTruthy();
  });

  it("does not retry duplicate local artwork URL when artwork_url already points to local endpoint", () => {
    const localUrl = "/api/catalog/tracks/local%3Aabc/artwork";
    const { container } = render(
      <Artwork
        track={{
          id: "local:abc",
          title: "Track",
          artist: "Ahmet Kilic",
          artwork_url: localUrl,
          has_local_file: true,
        }}
      />,
    );
    fireEvent.error(container.querySelector("img")!);
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText("AK")).toBeTruthy();
  });

  it("uses local artwork endpoint immediately when artwork_url is null and has_local_file is true", () => {
    const { container } = render(
      <Artwork
        track={{
          id: "local:xyz",
          title: "Local",
          artist: "Ahmet Kilic",
          artwork_url: null,
          has_local_file: true,
        }}
      />,
    );
    expect(container.querySelector("img")?.getAttribute("src")).toBe(
      "/api/catalog/tracks/local%3Axyz/artwork",
    );
  });

  it("resets failure state synchronously when track prop changes on a recycled row", () => {
    const { container, rerender } = render(
      <Artwork
        track={{
          id: "itunes:a",
          title: "A",
          artist: "Ahmet Kilic",
          artwork_url: "https://cdn.test/a.jpg",
          has_local_file: false,
        }}
      />,
    );
    fireEvent.error(container.querySelector("img")!);
    expect(container.querySelector("img")).toBeNull();

    rerender(
      <Artwork
        track={{
          id: "itunes:b",
          title: "B",
          artist: "Solomun",
          artwork_url: "https://cdn.test/b.jpg",
          has_local_file: false,
        }}
      />,
    );
    expect(container.querySelector("img")?.getAttribute("src")).toBe(
      "https://cdn.test/b.jpg",
    );
  });

  it("supports Library artist partial shape omitting has_local_file", () => {
    const { container } = render(
      <Artwork
        track={{
          id: "local:artist1",
          title: "Sample",
          artist: "Ahmet Kilic",
          artwork_url: "/api/catalog/tracks/local%3Aartist1/artwork",
        }}
      />,
    );
    expect(container.querySelector("img")?.getAttribute("src")).toBe(
      "/api/catalog/tracks/local%3Aartist1/artwork",
    );
  });
});
