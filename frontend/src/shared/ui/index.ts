// The shared UI kit. Screens import from here; docs/ui.md says when to use each piece.
export { default as NextStepCard } from './NextStepCard.vue';
export { default as NextStepDialog } from './NextStepDialog.vue';
export { rememberLater, stepToOffer, type LaterStore, type NextStep } from './nextSteps';
export { default as PageHeader } from './PageHeader.vue';
export { default as SectionCard } from './SectionCard.vue';
export { default as SkipLink } from './SkipLink.vue';
export { useColorMode } from './colorMode';
export { navigationFor, type ModuleNavigation, type Navigation, type NavItem } from './navigation';
export type { ShellPerson } from './person';
export { themeOptions } from './theme';
