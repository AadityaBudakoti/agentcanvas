import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import AgentCanvas from "./AgentCanvas";
import "./styles.css";

createRoot(document.getElementById("root")!).render(<StrictMode><AgentCanvas /></StrictMode>);
