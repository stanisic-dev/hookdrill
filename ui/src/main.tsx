import { createRoot } from "react-dom/client";
import { App } from "./App";
import "./styles.css";

document.documentElement.dataset.theme =
  localStorage.getItem("hookdrill-theme") ?? (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
const root = document.getElementById("root");
if (root) createRoot(root).render(<App />);
