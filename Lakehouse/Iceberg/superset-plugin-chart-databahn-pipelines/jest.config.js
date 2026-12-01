module.exports = {
  preset: 'ts-jest',
  testEnvironment: 'jsdom',
  roots: ['<rootDir>/test'],
  moduleFileExtensions: ['ts', 'tsx', 'js', 'jsx', 'json'],
  transform: {
    '^.+\\.tsx?$': 'ts-jest',
    '^.+\\.m?js$': ['babel-jest', { plugins: ['@babel/plugin-transform-modules-commonjs'] }],
  },
  // Published Superset and its transitive libraries include ESM in their Node entrypoints.
  transformIgnorePatterns: [],
  moduleNameMapper: {
    '\\.(png|jpg|gif|svg)$': '<rootDir>/test/__mocks__/mockExportString.js',
  },
};
