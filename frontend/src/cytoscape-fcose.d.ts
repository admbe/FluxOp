// cytoscape-fcose ships no type declarations; it is a Cytoscape extension
// registered with cytoscape.use(), so the default export is all we need.
declare module "cytoscape-fcose" {
  import type { Ext } from "cytoscape";

  const fcose: Ext;
  export default fcose;
}
