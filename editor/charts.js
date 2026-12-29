// Chart.js with only the parts used by the statistics page, and its zoom plugin (which needs hammerjs)
import { BarController, BarElement, CategoryScale, Chart, Legend, LinearScale, Tooltip } from "chart.js";
import zoomPlugin from "chartjs-plugin-zoom";

Chart.register(BarController, BarElement, CategoryScale, Legend, LinearScale, Tooltip, zoomPlugin);

export { Chart };
